"""Template-free collection shared by the independent download center.

Only explicitly selected deliverables are published. Raw dependencies stay in
the run directory for diagnostics. This service never invokes payroll code.
"""
from contextlib import contextmanager, nullcontext
from functools import partial
import datetime as dt
import time
import hashlib
import hashlib_compat
import json
import os
from pathlib import Path
import re
from generation_performance import profiled, transition, shared_cache, generation_context, TableExchange, stage
import shutil
from types import SimpleNamespace
import uuid

from collection_errors import CollectionFailure, collection_failure
from download_archive import archive_component, archive_filename
from download_rider_sources import format_rider_detail_csv, merge_rider_detail_csv
import fengshen_city_catalog as city_catalog
from fengshen_bill import (BILL_URL, RIDER_BILL_URL, WAYBILL_URL, BillCollectionError,
                           BillRequest, MonthlyBillRequest, BillPageCollector,
                           MonthlyBillPageCollector, atomic_json, validate_profile)
from fengshen_orders import OrderPageCollector, date_batches, validate_order_profile, SHANGHAI
from order_sources import prepare_order_files, problem_paths
from lanorange_mdr_catalog import (ALL_CITIES, SELECTABLE_CITIES, DATASETS as MDR_DATASETS,
                                   MONTH_DATASETS as MDR_MONTH_DATASETS,
                                   PRICE_DATASETS as MDR_PRICE_DATASETS,
                                   clean_months as mdr_clean_months,
                                   city_identity, match_city,
                                   source_key, source_directory,
                                   source_directory as mdr_source_directory,
                                   platform_months, validate_scope as mdr_validate_scope)
from parttime_source import (COLLECTION_LOCK, unpack_daily, validate_daily,
                             clean_rider_bill, format_rider_monthly_workbook)
import separation_filter
import price_archive
import rider_archive
from fengshen_merchant_protocol import KINDS as MERCHANT_DATASETS,MERCHANT,INVITATIONS,ATTENDANCE,LABELS as MERCHANT_LABELS

BAIZE_DATASET = "baize_employees"
OFFLINE_REFERRALS_DATASET = "offline_referrals"
RIDER_DAILY_DATASET = "rider_daily"
XIAOXIANG_RIDER_MONTHLY_DATASET = "xiaoxiang_rider_monthly"
DETAIL_ORDERS_DATASET = "detail_orders"
DETAIL_KESU_DATASET = "detail_kesu"
DETAIL_REVIEWS_DATASET = "detail_reviews"
DETAIL_DATASETS = (DETAIL_ORDERS_DATASET, DETAIL_KESU_DATASET, DETAIL_REVIEWS_DATASET)
RIDER_ARCHIVE_DATASET = "rider_archive"
RIDER_ORDER_DETAIL_DATASET = "rider_order_detail"
XIAOXIANG_ATTENDANCE_DATASET = "xiaoxiang_attendance_detail"
XIAOXIANG_PENALTY_DATASET = "xiaoxiang_penalty_detail"
XIAOXIANG_PENALTY_RAW_DATASET = "xiaoxiang_penalty_raw"
ACTIVITY_SITE_DATASET = "xiaoxiang_activity_site"
ACTIVITY_PERSON_DATASET = "xiaoxiang_activity_person"
XIAOXIANG_ACTIVITY_DATASETS = (ACTIVITY_SITE_DATASET, ACTIVITY_PERSON_DATASET)
XIAOXIANG_SNAPSHOT = frozenset((RIDER_ARCHIVE_DATASET, *XIAOXIANG_ACTIVITY_DATASETS))
XIAOXIANG_DATASETS = (RIDER_DAILY_DATASET, XIAOXIANG_RIDER_MONTHLY_DATASET) + DETAIL_DATASETS
XIAOXIANG_SELECTION = XIAOXIANG_DATASETS + (RIDER_ARCHIVE_DATASET,
                                            RIDER_ORDER_DETAIL_DATASET, XIAOXIANG_ATTENDANCE_DATASET,
                                            XIAOXIANG_PENALTY_DATASET, XIAOXIANG_PENALTY_RAW_DATASET,
                                            *XIAOXIANG_ACTIVITY_DATASETS)
XIAOXIANG_ALL_DATES_DAYS = 365
DATASETS = {
    **MERCHANT_LABELS,
    BAIZE_DATASET: "白泽员工资料（全量）",
    RIDER_DAILY_DATASET: "日维度骑手分析（小象灯塔）",
    XIAOXIANG_RIDER_MONTHLY_DATASET: "月维度骑手分析（小象灯塔）",
    RIDER_ARCHIVE_DATASET: "骑手档案（小象灯塔）",
    RIDER_ORDER_DETAIL_DATASET: "骑手订单明细（小象灯塔）",
    XIAOXIANG_ATTENDANCE_DATASET: "骑手出勤明细（小象灯塔）",
    XIAOXIANG_PENALTY_DATASET: "问题单扣罚（小象灯塔）",
    XIAOXIANG_PENALTY_RAW_DATASET: "扣款明细（小象灯塔）",
    ACTIVITY_SITE_DATASET: "平台活动站维度（小象灯塔）",
    ACTIVITY_PERSON_DATASET: "平台活动人维度（小象灯塔）",
    DETAIL_ORDERS_DATASET: "配送订单明细（小象灯塔）",
    DETAIL_KESU_DATASET: "配送客诉明细（小象灯塔）",
    DETAIL_REVIEWS_DATASET: "配送评价明细（小象灯塔）",
    "delivery_fee": "配送费", "penalty": "违规扣款", "rider_monthly": "风神骑手月度 UB 账单",
    "fraud": "欺诈单", "problem": "问题单", "delivery_waybill": "运单数据",
    "receive_account": "骑手风神绑定", "rider_detail": "骑手数据明细", "rider_info": "骑手信息导出",
    "rider_activity_detail": "骑士活动明细",
    "offline_referrals": "线下内推",
    "payment_binding": "骑手支付绑定（生成表）", "goods_rent": "物资租用登记",
    "salary_plan_binding": "薪资方案绑定",
    "abnormal_followup": "异常骑手跟进（生成表）",
    "xiaoxiang_abnormal_followup": "小象异常骑手跟进（生成表）",
    "abnormal_riders": "异常骑手整理（生成表）",
    "deduction_rebind": "扣款方案换绑情况（生成表）",
    **{key: '新蓝橙' + value['label'] for key, value in MDR_DATASETS.items()},
}
MONTHLY_DATASETS = frozenset({"rider_monthly", "receive_account"})
SNAPSHOT_DATASETS = frozenset({"rider_info", "goods_rent", "salary_plan_binding"})
# 异常骑手跟进（生成表）自动关联的来源资料，勾选该项时随任务一并采集。
FOLLOWUP_DEPENDENCIES = ('payment_binding', 'rider_monthly', 'goods_rent',
                         'lcmdr_part_price', 'lcmdr_archive')
# 异常骑手跟进（兼职精简模式）仅分析发薪未绑与兼职无单价，不采集风神 UB 账单和物资租用登记。
FOLLOWUP_PARTTIME_DEPENDENCIES = ('payment_binding', 'lcmdr_part_price', 'lcmdr_archive')
# 异常骑手整理（生成表）只依赖新蓝橙资料，按「全部城市」全量交付生成一份工作簿。
ABNORMAL_RIDERS_DEPENDENCIES = ('lcmdr_batch_exit', 'lcmdr_exit',
                                'lcmdr_exit_report', 'lcmdr_leave',
                                'lcmdr_archive')
# 小象异常骑手跟进（生成表）自动关联小象灯塔、新蓝橙与商翼 5 项全量源资料，不依赖风神登录。
XIAOXIANG_FOLLOWUP_DEPENDENCIES = (
    RIDER_ARCHIVE_DATASET,
    RIDER_DAILY_DATASET,
    'lcmdr_part_price',
    'lcmdr_archive',
    BAIZE_DATASET,
)
# 扣款方案换绑情况（生成表）依赖风神骑手数据明细、薪资方案绑定与月度 UB 账单，免短信验证与外部登录。
DEDUCTION_REBIND_DEPENDENCIES = ('rider_detail', 'salary_plan_binding', 'rider_monthly')
GENERATOR_DEPENDENCIES = {'abnormal_followup': FOLLOWUP_DEPENDENCIES,
                          'xiaoxiang_abnormal_followup': XIAOXIANG_FOLLOWUP_DEPENDENCIES,
                          'abnormal_riders': ABNORMAL_RIDERS_DEPENDENCIES,
                          'deduction_rebind': DEDUCTION_REBIND_DEPENDENCIES}
# 已有专属业务排版的生成表与成品表，发布时保留原生排版，禁止二次覆盖导致跨城市排版不一致与耗时飙升。
NATIVE_FORMATTED_DATASETS = frozenset({
    'abnormal_followup',
    'xiaoxiang_abnormal_followup',
    'payment_binding',
    'abnormal_riders',
    'deduction_rebind',
    'salary_plan_binding',
    'rider_monthly',
    'rider_activity_detail',
    'offline_referrals',
    'invitation_records',
    'invitation_summary',
    'delivery_waybill',
    'attendance_detail',
    'xiaoxiang_attendance_detail',
    'xiaoxiang_penalty_detail',
    'xiaoxiang_penalty_raw',
    'xiaoxiang_rider_monthly',
    'rider_order_detail',
    'rider_daily',
    'rider_archive',
    'xiaoxiang_activity_site',
    'xiaoxiang_activity_person',
    'detail_orders',
    'detail_kesu',
    'detail_reviews',
})


def followup_dependencies(followup_mode=None):
    from abnormal_followup import FOLLOWUP_MODE_PARTTIME, normalize_followup_mode
    mode = normalize_followup_mode(followup_mode)
    return FOLLOWUP_PARTTIME_DEPENDENCIES if mode == FOLLOWUP_MODE_PARTTIME else FOLLOWUP_DEPENDENCIES


def expand_followup_datasets(datasets, followup_mode=None):
    """生成表自动关联来源资料，返回扩展后的资料列表（幂等）。"""
    values = list(datasets)
    for generator, dependencies in GENERATOR_DEPENDENCIES.items():
        if generator in values:
            deps = followup_dependencies(followup_mode) if generator == 'abnormal_followup' else dependencies
            for dependency in deps:
                if dependency not in values:
                    values.append(dependency)
    return values
PHASES = frozenset({"queued", "preparing", "waiting_collection", "waiting_login", "waiting_manual",
                    "submitting", "waiting_export", "downloading", "validating", "generating", "publishing", "completed", "failed"})
SUBMISSION_STATES = frozenset({"not_submitted", "submitted", "unknown"})
PROFILES = {
    "agency_daily": "fengshen_bill.profile.json", "rider_monthly": "fengshen_rider_bill.profile.json",
    "issue_orders": "fengshen_orders.profile.json",
}


class ValidationError(ValueError):
    pass


class DownloadCancelled(BillCollectionError):
    pass


def _failure(exc, phase, dataset=""):
    safe = collection_failure(exc, phase, dataset)
    for field, allowed in (("failure_phase", PHASES), ("submission_state", SUBMISSION_STATES)):
        value = getattr(exc, "download_" + field, None)
        if isinstance(value, str) and value in allowed:
            safe.diagnostics[field] = value
    return CollectionFailure(str(safe).replace("核算已停止", "下载已停止"), safe.diagnostics)


def cities():
    try:
        return city_catalog.all_cities()
    except city_catalog.CityCatalogError as exc:
        raise ValidationError(str(exc)) from None


def refresh_cities(force=False):
    """从风神刷新城市清单；失败时静默保留缓存，不阻断下载中心打开。"""
    try:
        return city_catalog.refresh(force=force)
    except Exception:
        return city_catalog.snapshot()


def get_options():
    from task_catalog import generators
    snapshot = city_catalog.snapshot()
    mdr_cities = []
    mdr_projects = []
    mdr_cities_source = 'fallback'
    try:
        import lanorange_mdr_directory as mdr_dir
        from binding_source_auth import session_path
        mdr_allowed_projects = list(mdr_dir.ALLOWED_PROJECTS)
        if session_path('lanorange_mdr').exists():
            mdr_data = mdr_dir.cached_data() or {}
            for item in mdr_data.get('cities') or []:
                cname = mdr_dir.normalize_name(item.get('name'))
                cid = str(item.get('id') or '').strip()
                if cname and cid and not any(existing['name'] == cname for existing in mdr_cities):
                    mdr_cities.append({
                        'name': cname,
                        'id': cid,
                        'project_codes': list(item.get('project_codes') or []),
                        'project_names': list(item.get('project_names') or []),
                    })
            for proj in mdr_data.get('projects') or []:
                code = str(proj.get('code') or '').strip()
                pname = str(proj.get('name') or '').strip()
                if code and pname:
                    mdr_projects.append({'code': code, 'name': pname})
            if mdr_cities:
                mdr_cities_source = 'lanorange_mdr'
    except Exception:
        mdr_cities = []
        mdr_projects = []
        mdr_allowed_projects = ['淘宝闪购', '闪购城代', '小象超市', '闪购高校']
    return {"cities": [{"name": name, "id": code,
                        **({"disabled": True, "note": "已下架"} if name in city_catalog.OFF_SHELF_CITIES else {})}
                       for name, code in snapshot["cities"].items()],
            "cities_source": snapshot["source"], "cities_updated_at": snapshot["updated_at"],
            "mdr_cities": mdr_cities, "mdr_cities_source": mdr_cities_source,
            "mdr_projects": mdr_projects, "mdr_allowed_projects": mdr_allowed_projects,
            "datasets": [{"id": key, "label": label,
                          "group": 'baize' if key == BAIZE_DATASET else 'xiaoxiang' if key in XIAOXIANG_SELECTION or key == 'xiaoxiang_abnormal_followup' else 'lanorange_mdr' if key in MDR_DATASETS or key == 'abnormal_riders' else 'fengshen',
                          "scope": 'all' if key == BAIZE_DATASET or key in XIAOXIANG_SELECTION or key in ('abnormal_riders', 'xiaoxiang_abnormal_followup') else 'city'}
                         for key, label in DATASETS.items()],
            "generators": generators(), "timezone": "Asia/Shanghai", "order_window_days": 60, "problem_window_days": 90}


def covered_months(start, end):
    year, month = start.year, start.month
    result = []
    while True:
        result.append(f"{year:04d}-{month:02d}")
        if (year, month) == (end.year, end.month):
            return result
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)


def validate_request(payload, today=None):
    from task_catalog import intent
    try:
        task_intent = intent(payload) if isinstance(payload, dict) else {}
    except ValueError as exc:
        raise ValidationError(str(exc)) from None
    if not isinstance(payload, dict):
        raise ValidationError("下载参数必须为对象")
    if "refresh_history" in payload and type(payload["refresh_history"]) is not bool:
        raise ValidationError("历史数据刷新选项必须为布尔值")
    if "order_export_concurrency" in payload and (
            type(payload["order_export_concurrency"]) is not int
            or payload["order_export_concurrency"] not in (1, 2, 3)):
        raise ValidationError("运单导出并发数只能为 1、2 或 3")
    if "waybill_all_city_send" in payload and type(payload["waybill_all_city_send"]) is not bool:
        raise ValidationError("运单全城送筛选选项必须为布尔值")
    if "xiaoxiang_all_dates" in payload and type(payload["xiaoxiang_all_dates"]) is not bool:
        raise ValidationError("灯塔不限日期选项必须为布尔值")
    if "lanorange_months" in payload:
        try:
            payload = {**payload, "lanorange_months": mdr_clean_months(payload["lanorange_months"])}
        except ValueError as exc:
            raise ValidationError(str(exc)) from None
    def mdr_clean(values):
        try:
            return mdr_clean_months(values)
        except ValueError as exc:
            raise ValidationError(str(exc)) from None
    selected_cities, selected = payload.get("cities"), payload.get("datasets")
    if payload.get("waybill_all_city_send") is True and not (
            isinstance(selected, list) and "delivery_waybill" in selected):
        raise ValidationError("仅运单数据支持全城送筛选")
    if 'merchant_by_city' in payload and type(payload['merchant_by_city']) is not bool:raise ValidationError('城市商家选项必须为布尔值')
    if 'invitation_all_months' in payload and type(payload['invitation_all_months']) is not bool:raise ValidationError('线上拉新导出全部月份选项必须为布尔值')
    if isinstance(selected,list) and selected and all(isinstance(kind,str) and kind in MERCHANT_DATASETS for kind in selected):
        if not selected or any(not isinstance(kind,str) or kind not in MERCHANT_DATASETS for kind in selected) or task_intent.get('task_kind','download')!='download':raise ValidationError('商家资料请单独下载，可同时选择邀请记录和出勤明细')
        legacy=selected_cities in (None,[],[MERCHANT]) and not payload.get('merchant_by_city')
        if not legacy:
            try:allowed=city_catalog.selectable_cities()
            except city_catalog.CityCatalogError as error:raise ValidationError(str(error)) from None
            if not isinstance(selected_cities,list) or not selected_cities or any(not isinstance(city,str) or city not in allowed for city in selected_cities):raise ValidationError('请选择配置列表中的一个或多个城市商家')
        today=today or dt.datetime.now(SHANGHAI).date()
        if ATTENDANCE in selected:
            try:
                if any(not isinstance(payload.get(k),str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}',payload[k]) for k in ('start','end')):raise ValueError()
                first,last=dt.date.fromisoformat(payload['start']),dt.date.fromisoformat(payload['end'])
                if first>last or first<today-dt.timedelta(days=90) or last>=today:raise ValueError()
            except ValueError:raise ValidationError('出勤明细须选择最近90天内、早于今天的有效起止日期') from None
        elif INVITATIONS in selected and payload.get('invitation_all_months') is False:
            try:
                if any(not isinstance(payload.get(k),str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}',payload[k]) for k in ('start','end')):raise ValueError()
                first,last=dt.date.fromisoformat(payload['start']),dt.date.fromisoformat(payload['end'])
                if first>last or last>today:raise ValueError()
            except ValueError:raise ValidationError('线上拉新按月筛选须选择有效的起止日期（不能晚于今天）') from None
        else:first=last=today
        if any(key in payload and type(payload[key]) is not bool for key in ('include_separation', 'exclude_separation')):
            raise ValidationError("取分离站点选项必须为布尔值")
        return {**task_intent,'cities':[MERCHANT] if legacy else list(dict.fromkeys(selected_cities)),**({} if legacy else {'merchant_by_city':True}),**({'invitation_all_months':payload['invitation_all_months']} if 'invitation_all_months' in payload else {}),**({'exclude_separation':payload['exclude_separation']} if 'exclude_separation' in payload else {'include_separation':True} if payload.get('include_separation') else {}),'datasets':[k for k in DATASETS if k in selected],'start':first.isoformat(),'end':last.isoformat(),'months':covered_months(first,last)}
    if isinstance(selected, list) and any(key in XIAOXIANG_SELECTION for key in selected):
        if (task_intent.get('task_kind', 'download') != 'download'
                or not all(isinstance(key, str) and key in XIAOXIANG_SELECTION for key in selected)):
            raise ValidationError('小象灯塔资料请单独下载，不能与风神或蓝橙资料混合')
        keys = [key for key in DATASETS if key in selected]
        today = today or dt.datetime.now(SHANGHAI).date()
        dated = [key for key in keys if key not in XIAOXIANG_SNAPSHOT]
        if not dated:
            # 骑手档案与平台活动是导出时刻的当前快照，不按日期筛选。
            return {**task_intent, 'cities': [ALL_CITIES], 'datasets': keys,
                    'start': today.isoformat(), 'end': today.isoformat(),
                    'months': [today.strftime('%Y-%m')]}
        if set(dated) <= {XIAOXIANG_PENALTY_DATASET, XIAOXIANG_PENALTY_RAW_DATASET, XIAOXIANG_RIDER_MONTHLY_DATASET}:
            try:
                if any(not isinstance(payload.get(field), str)
                       or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', payload[field]) for field in ('start', 'end')):
                    raise ValueError()
                first, last = dt.date.fromisoformat(payload['start']), dt.date.fromisoformat(payload['end'])
            except ValueError:
                raise ValidationError('请选择有效的开始和结束日期') from None
            if first > last:
                raise ValidationError('开始日期不能晚于结束日期')
            if last > today:
                raise ValidationError('不能选择未来日期')
            if (last - first).days + 1 > 92:
                raise ValidationError('日期区间最长92天')
            return {**task_intent, 'cities': [ALL_CITIES], 'datasets': keys,
                    'start': first.isoformat(), 'end': last.isoformat(),
                    'months': covered_months(first, last)}
        label = DATASETS[dated[0]] if len(dated) == 1 else '小象灯塔资料'
        all_dates = payload.get('xiaoxiang_all_dates') is True
        last = today - dt.timedelta(days=1)
        if all_dates:
            # 全量口径固定为近 12 个月且截止昨天，忽略前端残留的日期区间。
            first = today - dt.timedelta(days=XIAOXIANG_ALL_DATES_DAYS)
        elif payload.get('start') is None and payload.get('end') is None:
            first = last
        else:
            try:
                if any(not isinstance(payload.get(field), str)
                       or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', payload[field]) for field in ('start', 'end')):
                    raise ValueError()
                first, last = dt.date.fromisoformat(payload['start']), dt.date.fromisoformat(payload['end'])
            except ValueError:
                raise ValidationError('请选择有效的开始和结束日期') from None
            if first > last:
                raise ValidationError('开始日期不能晚于结束日期')
            if last > today - dt.timedelta(days=1):
                raise ValidationError('{}只能选择昨天及更早的日期'.format(label))
            if (last - first).days + 1 > 31:
                raise ValidationError('{}日期区间最长31天'.format(label))
        return {**task_intent, 'cities': [ALL_CITIES], 'datasets': keys,
                'start': first.isoformat(), 'end': last.isoformat(), 'months': covered_months(first, last),
                **({'xiaoxiang_all_dates': True} if all_dates else {})}
    if isinstance(selected, list) and BAIZE_DATASET in selected:
        if len(selected) != 1 or selected[0] != BAIZE_DATASET or task_intent.get('task_kind', 'download') != 'download':
            raise ValidationError('全量员工资料仅支持独立下载，请单独选择白泽商翼资料')
        raw_account_type = payload.get('baize_account_type')
        if raw_account_type is not None and raw_account_type not in ('xiaoxiang', 'shanggou'):
            raise ValidationError('商翼账号类型无效，仅支持 xiaoxiang 或 shanggou')
        today = today or dt.datetime.now(SHANGHAI).date()
        return {**task_intent, 'cities': [ALL_CITIES], 'datasets': [selected[0]],
                'start': today.isoformat(), 'end': today.isoformat(), 'months': [today.strftime('%Y-%m')],
                **({'baize_account_type': raw_account_type} if raw_account_type else {})}
    mdr_only = isinstance(selected, list) and bool(selected) and all(
        isinstance(key, str) and key in MDR_DATASETS for key in selected)
    if mdr_only:
        is_payroll_source = payload.get('task_kind') == 'payroll_source'
        if not is_payroll_source and task_intent.get('task_kind', 'download') != 'download':
            raise ValidationError('新蓝橙原始资料只支持资料下载任务')
        raw_cities = payload.get('cities') if isinstance(payload.get('cities'), list) else []
        allow_all_mdr = is_payroll_source and raw_cities == [ALL_CITIES]
        if allow_all_mdr:
            chosen = [ALL_CITIES]
        else:
            chosen = [city.removesuffix('市') if isinstance(city, str) else city
                      for city in raw_cities if city not in (ALL_CITIES, '全部城市')]
            chosen = list(dict.fromkeys(chosen))
            if not chosen:
                raise ValidationError('新蓝橙资料需要选择至少一个城市')
            try:
                import lanorange_mdr_directory as mdr_dir
                authorized_mdr = mdr_dir.cached_names()
                if authorized_mdr is None:
                    from binding_source_auth import session_path
                    if session_path('lanorange_mdr').exists():
                        mdr_data = mdr_dir.load()
                        authorized_mdr = {
                            mdr_dir.normalize_name(c.get('name'))
                            for c in (mdr_data.get('cities') or [])
                            if c.get('name')
                        }
                authorized_mdr = authorized_mdr or set()
            except Exception:
                authorized_mdr = set()
            allowed_mdr = set(SELECTABLE_CITIES) | authorized_mdr
            if any(not isinstance(city, str) or city not in allowed_mdr for city in chosen):
                raise ValidationError('新蓝橙城市不在可选范围，请从配置的城市列表中选择')
        today = today or dt.datetime.now(SHANGHAI).date()
        try:
            if payload.get('start') is None and payload.get('end') is None:
                first = last = today
            else:
                if any(not isinstance(payload.get(field), str)
                       or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', payload[field]) for field in ('start', 'end')):
                    raise ValueError()
                first, last = dt.date.fromisoformat(payload['start']), dt.date.fromisoformat(payload['end'])
                if first > last:
                    raise ValueError()
        except ValueError:
            raise ValidationError('请选择有效的开始和结束日期') from None
        keys = [key for key in DATASETS if key in selected]
        months = mdr_clean(payload.get('lanorange_months'))
        if not months and any(key in MDR_PRICE_DATASETS or key in MDR_MONTH_DATASETS for key in keys):
            months = covered_months(first, last)
        try:
            for key in keys:
                if key in MDR_PRICE_DATASETS or key in MDR_MONTH_DATASETS:
                    mdr_validate_scope(key, months)
        except ValueError as error:
            raise ValidationError(str(error)) from None
        raw_mdr_projects = payload.get('mdr_projects')
        mdr_projects = []
        if isinstance(raw_mdr_projects, list):
            mdr_projects = list(dict.fromkeys(
                str(p).strip() for p in raw_mdr_projects if isinstance(p, str) and str(p).strip()
            ))
        return {**task_intent, 'cities': chosen, 'datasets': keys,
                'start': first.isoformat(), 'end': last.isoformat(),
                'months': months or covered_months(first, first),
                **({'lanorange_months': months} if months else {}),
                **({'mdr_projects': mdr_projects} if mdr_projects else {})}
    if isinstance(selected, list) and selected == ['abnormal_riders']:
        today = today or dt.datetime.now(SHANGHAI).date()
        return {**task_intent, 'cities': [ALL_CITIES],
                'datasets': ['abnormal_riders'],
                'start': today.isoformat(), 'end': today.isoformat(),
                'months': covered_months(today, today)}
    if isinstance(selected, list) and selected == ['xiaoxiang_abnormal_followup']:
        try:
            for field in ("start", "end"):
                if not isinstance(payload.get(field), str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", payload[field]):
                    raise ValueError()
            first, last = dt.date.fromisoformat(payload["start"]), dt.date.fromisoformat(payload["end"])
        except ValueError:
            raise ValidationError("请选择有效的开始和结束日期") from None
        if first > last:
            raise ValidationError("开始日期不能晚于结束日期")
        today = today or dt.datetime.now(SHANGHAI).date()
        if last > today:
            raise ValidationError("周期资料不能选择未来日期")
        chosen_cities = []
        if isinstance(selected_cities, list):
            for c in selected_cities:
                if isinstance(c, str) and c.strip():
                    name = c.strip()
                    if name != ALL_CITIES and name.endswith('市') and len(name) > 1:
                        name = name[:-1]
                    if name not in chosen_cities:
                        chosen_cities.append(name)
        if not chosen_cities or ALL_CITIES in chosen_cities:
            chosen_cities = [ALL_CITIES]
        return {**task_intent, 'cities': chosen_cities,
                'datasets': ['xiaoxiang_abnormal_followup'],
                'start': first.isoformat(), 'end': last.isoformat(),
                'months': covered_months(first, last),
                'mdr_projects': ['小象超市']}
    try:
        allowed = city_catalog.selectable_cities()
    except city_catalog.CityCatalogError as exc:
        raise ValidationError(str(exc)) from None
    if isinstance(selected_cities, list):
        off_shelf = [city for city in selected_cities
                     if isinstance(city, str) and city in city_catalog.OFF_SHELF_CITIES]
        if off_shelf:
            raise ValidationError("、".join(dict.fromkeys(off_shelf)) + " 已下架，不能新建下载任务")
    if not isinstance(selected_cities, list) or not selected_cities or any(
        not isinstance(city, str) or city not in allowed for city in selected_cities
    ):
        raise ValidationError("请选择配置列表中的一个或多个城市")
    if not isinstance(selected, list) or not selected or any(
        not isinstance(kind, str) or kind not in DATASETS for kind in selected
    ):
        raise ValidationError("请选择一种或多种下载资料")
    try:
        for field in ("start", "end"):
            if not isinstance(payload.get(field), str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", payload[field]):
                raise ValueError()
        first, last = dt.date.fromisoformat(payload["start"]), dt.date.fromisoformat(payload["end"])
    except ValueError:
        raise ValidationError("请选择有效的开始和结束日期") from None
    if first > last:
        raise ValidationError("开始日期不能晚于结束日期")
    today = today or dt.datetime.now(SHANGHAI).date()
    if ATTENDANCE in selected and (first < today-dt.timedelta(days=90) or last >= today):
        raise ValidationError('出勤明细须选择最近90天内、早于今天的有效起止日期')
    if any(kind not in MONTHLY_DATASETS | SNAPSHOT_DATASETS for kind in selected) and last > today:
        raise ValidationError("周期资料不能选择未来日期")
    if MONTHLY_DATASETS.intersection(selected) and (last.year, last.month) > (today.year, today.month):
        raise ValidationError("月度资料不能选择未来月份")
    if set(selected) & {"fraud", "problem", "delivery_waybill"}:
        window_days = 60 if set(selected) & {"fraud", "delivery_waybill"} else 90
        try:
            date_batches(first.isoformat(), last.isoformat(), today=today, max_days=window_days)
        except BillCollectionError as exc:
            raise ValidationError(str(exc).replace("核算已停止", "下载未启动")) from None
    if any(key in payload and type(payload[key]) is not bool for key in ('include_separation', 'exclude_separation')):
        raise ValidationError("取分离站点选项必须为布尔值")
    followup_mode_extra = {}
    if 'followup_mode' in payload and payload['followup_mode'] is not None:
        from abnormal_followup import FOLLOWUP_MODE_PARTTIME, normalize_followup_mode
        try:
            norm_mode = normalize_followup_mode(payload['followup_mode'])
        except ValueError as exc:
            raise ValidationError(str(exc)) from None
        if norm_mode == FOLLOWUP_MODE_PARTTIME:
            followup_mode_extra['followup_mode'] = FOLLOWUP_MODE_PARTTIME
    raw_mdr_projects = payload.get('mdr_projects')
    mdr_projects = list(dict.fromkeys(
        str(p).strip() for p in raw_mdr_projects if isinstance(p, str) and str(p).strip()
    )) if isinstance(raw_mdr_projects, list) else []
    return {**task_intent, "cities": list(dict.fromkeys(selected_cities)),
            **({'merchant_by_city': True} if set(selected) & MERCHANT_DATASETS else {}),
            "datasets": [key for key in DATASETS if key in selected],
            "start": first.isoformat(), "end": last.isoformat(),
            "months": covered_months(first, last),
            **followup_mode_extra,
            **({'mdr_projects': mdr_projects} if mdr_projects else {}),
            **({"exclude_separation": payload['exclude_separation']} if 'exclude_separation' in payload
               else {"include_separation": True} if payload.get("include_separation") else {}),
            **({"refresh_history": True} if payload.get("refresh_history") else {}),
            **({"order_export_concurrency": payload["order_export_concurrency"]}
               if "order_export_concurrency" in payload else {}),
            **({"waybill_all_city_send": True} if payload.get("waybill_all_city_send") else {}),
            **({"invitation_all_months": payload["invitation_all_months"]} if "invitation_all_months" in payload else {})}


def _order_batch_cache_path(owner):
    owner_text = str(owner or "").strip()
    if not owner_text:
        return None
    owner_key = hashlib.sha256(owner_text.encode("utf-8")).hexdigest()[:24]
    return Path(__file__).resolve().parent / ".local_downloads" / "order_cache" / owner_key / "sources.sqlite3"


def _log_order_business_summary(city, plan, result, pipeline, staged_files, log):
    """输出问题单/欺诈单采集、缓存命中、分类统计与成品生成的高价值业务日志。"""
    batches = result.get("order_batches") or []
    waybills_total = sum(int((b or {}).get("waybills") or 0) for b in batches if isinstance(b, dict))
    cached_days = int((getattr(pipeline, "metrics", None) or {}).get("cached_days") or 0)
    cache_note = f"（断点续传复用 {cached_days} 天已下批次）" if cached_days > 0 else "（实时平台采集）"
    prob = result.get("问题单") if isinstance(result.get("问题单"), dict) else None
    svc_note = f"，服务奖惩 {int(prob.get('service_rows') or 0):,} 条" if prob and prob.get("service_rows") is not None else ""
    log(f"【{city}】运单与奖惩数据就绪（{plan.start} 至 {plan.end}）：运单 {waybills_total:,} 条{svc_note}{cache_note}")

    fraud = result.get("欺诈单") if isinstance(result.get("欺诈单"), dict) else None
    if fraud is not None:
        log(f"【{city}】欺诈单筛选完成：共 {int(fraud.get('rows') or 0):,} 条")

    if prob is not None:
        type_counts = prob.get("type_counts") or {}
        parts = [f"{k} {int(v):,} 条" for k, v in type_counts.items() if int(v or 0) > 0]
        detail_text = " · ".join(parts) if parts else "无命中明细"
        log(f"【{city}】问题单分类统计（合计 {int(prob.get('rows') or 0):,} 条）：{detail_text}")
        sep = prob.get("separation_filter") or {}
        sep_sum = sep.get("summary") if isinstance(sep, dict) else None
        if isinstance(sep_sum, dict) and sep_sum.get("rows_before") is not None:
            direction_label = "仅保留取分离" if sep.get("direction") == "only" else "排除取分离"
            log(f"【{city}】站点口径过滤（{direction_label}）：{int(sep_sum['rows_before']):,} → {int(sep_sum['rows_after']):,} 条")

    visible_names = [f["name"] for f in (staged_files or []) if isinstance(f, dict) and not f.get("record_hidden") and f.get("name")]
    if visible_names:
        log(f"【{city}】成品生成完成（{len(visible_names)} 个）：{'、'.join(visible_names)}")


def _problem_deliverable_filename(city, start, end, role):
    """生成问题单交付文件名：深圳26年11月问题单.xlsx / 深圳26年11月问题单(汇总).xlsx。"""
    s = str(start or "").strip()
    e = str(end or "").strip()
    period = ""
    try:
        sd = dt.date.fromisoformat(s[:10])
        ed = dt.date.fromisoformat(e[:10]) if e else sd
        sy, ey = sd.year % 100, ed.year % 100
        if sd.year == ed.year and sd.month == ed.month:
            period = f"{sy:02d}年{sd.month}月"
        elif sd.year == ed.year:
            period = f"{sy:02d}年{sd.month}-{ed.month}月"
        else:
            period = f"{sy:02d}年{sd.month}月-{ey:02d}年{ed.month}月"
    except ValueError:
        period = f"{s}至{e}" if (s and e) else (s or e)
    suffix = "问题单(汇总)" if role == "problem_summary" else "问题单"
    return f"{city}{period}{suffix}.xlsx"


def _checkpoint(cancelled):
    if cancelled.is_set():
        raise DownloadCancelled("下载任务已取消")


def _load_profile(dataset, agency_id):
    try:
        profile = json.loads(Path(__file__).with_name(PROFILES[dataset]).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise BillCollectionError("所选资料的风神页面配置不可用，请联系管理员") from None
    if not isinstance(profile, dict):
        raise BillCollectionError("风神页面配置格式无效")
    profile["expected_agency_id"] = agency_id
    (validate_order_profile if dataset == "issue_orders" else validate_profile)(profile)
    if profile.get("dataset") != dataset or profile.get("selection_mode") != "target_city":
        raise BillCollectionError("风神页面配置不支持当前城市范围")
    return profile


class BrowserRunner:
    def __init__(self, page, auth, log, cancelled):
        self.page, self.auth, self.log, self.cancelled = page, auth, log, cancelled

    def _navigate(self, url, profile):
        _checkpoint(self.cancelled)
        try:
            self.auth.navigate(url)
        except Exception as exc:
            raise _failure(exc, "navigation", profile["dataset"]) from None
        try:
            self.auth.ensure(url, profile)
        except Exception as exc:
            raise _failure(exc, "auth_check", profile["dataset"]) from None

    def _profile(self, dataset, agency_id):
        # Profile validation is entirely local and precedes every browser or
        # export operation. Preserve that proof so a repaired configuration can
        # safely retry only this unfinished item.
        try:
            return _load_profile(dataset, agency_id)
        except Exception as exc:
            failure = _failure(exc, "input_validation", dataset)
            failure.diagnostics.update(failure_phase="preparing", submission_state="not_submitted")
            raise failure from None

    def daily(self, plan, raw, selected):
        profile = self._profile("agency_daily", plan.agency_id)
        self._navigate(BILL_URL, profile)
        request = BillRequest(plan.start, plan.end, False, False, plan.agency_id,
                              sub_bill_types=tuple(kind for kind, key in ((1, "delivery_fee"), (2, "penalty")) if key in selected))
        return BillPageCollector(self.page, profile, raw, log=self.log,
                                 auth=lambda force=False: self.auth.ensure(BILL_URL, profile, force)).collect(request)

    def monthly(self, plan, raw):
        profile = self._profile("rider_monthly", plan.agency_id)
        self._navigate(RIDER_BILL_URL, profile)
        return MonthlyBillPageCollector(self.page, profile, raw, log=self.log,
                                        auth=lambda force=False: self.auth.ensure(RIDER_BILL_URL, profile, force)).collect(MonthlyBillRequest(plan.month))

    def orders(self, plan, raw, selected):
        profile = self._profile("issue_orders", plan.agency_id)
        self._navigate(WAYBILL_URL, profile)
        return OrderPageCollector(self.page, profile, raw, log=self.log,
                                  auth=lambda force=False: self.auth.ensure(WAYBILL_URL, profile, force)).collect_batches(
                                      plan.start, plan.end, self.cancelled, include_violations="problem" in selected)

    def rider_source(self, plan, raw, kind):
        from download_rider_sources import collect_rider_source
        from fengshen_auth import reveal_edge, conceal_edge
        try:
            return collect_rider_source(self.page, self.auth, plan, raw, kind, self.log, self.cancelled,
                                        reveal=reveal_edge, conceal=conceal_edge)
        except Exception as exc:
            raise _failure(exc, "collect", kind) from None

    def resume_detail(self, plan, raw, source_dir):
        from download_rider_recovery import recover_rider_detail
        from fengshen_auth import reveal_edge, conceal_edge
        try:
            return recover_rider_detail(self.page, self.auth, plan, raw, source_dir, self.log, self.cancelled,
                                        reveal=reveal_edge, conceal=conceal_edge)
        except Exception as exc:
            raise _failure(exc, "collect", "rider_detail") from None


@contextmanager
def _open_runner(config, log, cancelled, notify):
    import threading
    from fengshen_auth import BROKER
    from fengshen_http import FengshenHttpClient
    from fengshen_http_auth import HTTPAuth
    from fengshen_http_daily import DailyHttpCollector
    from fengshen_http_reports import ReportHttpCollector
    from fengshen_http_riders import RiderHttpCollector
    _checkpoint(cancelled)
    shared_collection = bool(config.get("_payroll_shared_collection"))
    bypass_broker_op = bool(config.get("_payroll_bypass_broker_op"))
    waiting_logged = False
    if not shared_collection:
        while not COLLECTION_LOCK.acquire(timeout=0.25):
            _checkpoint(cancelled)
            if not waiting_logged:
                notify({"state": "waiting_collection"})
                log("正在等待其他采集任务结束")
                waiting_logged = True
    try:
        _checkpoint(cancelled)
        if not bypass_broker_op:
            while BROKER.status(config["owner"])["busy"]:
                _checkpoint(cancelled)
                notify({"state": "waiting_login"})
                if not waiting_logged:
                    log("正在等待当前登录操作结束")
                    waiting_logged = True
                cancelled.wait(0.25)
        broker_ctx = (
            BROKER.operation(config["owner"], cancelled, notify, transport="http", shared=True)
            if bypass_broker_op
            else BROKER.operation(config["owner"], cancelled, notify, transport="http")
        )
        with broker_ctx:
            clients = []
            try:
                lane_local = threading.local()
                def lane_log(message, *args, **kwargs):
                    # 并行预取时按线程缓冲日志，主流程回放，避免并发改写任务状态。
                    buffer = getattr(lane_local, "buffer", None)
                    if buffer is None:
                        log(message, *args, **kwargs)
                    else:
                        buffer.append((message, args, kwargs))
                client = FengshenHttpClient(BROKER.vault.load(), cancelled=cancelled)
                clients.append(client)
                auth = HTTPAuth(client, BROKER, cancelled, lane_log,
                                wait_export_indefinitely=config.get('task_kind') == 'payroll_source',
                                wait_login_indefinitely=config.get('task_kind') == 'payroll_source',
                                owner=config.get('owner'))
                auth.ensure()
                client.auth_handler = lambda: auth.ensure(force=True)
                refresh_lock, export_lock = threading.Lock(), threading.Lock()
                runners = []

                def refresh_lane(target):
                    # 多会话共享同一登录态；任一路刷新后同步 Cookie，避免重复登录。
                    with refresh_lock:
                        auth.ensure(force=True)
                        state = client.storage_state()
                        for item in clients:
                            item.reload_state(state)
                    if target.current_agency:
                        target.select_city(target.current_agency)

                class LockedAuth:
                    def __init__(self, base):
                        self.base = base

                    def export_code(self, client=None):
                        # 平台导出短信验证只有一条活动通道，多路导出必须串行确认。
                        with export_lock:
                            return self.base.export_code(client)

                    def mark_export_verified(self):
                        with export_lock:
                            return self.base.mark_export_verified()

                class HTTPRunner:
                    parallel_sources = True
                    batch_sources = True
                    generation_processes = True

                    def __init__(self, client, auth, activity_cache=None):
                        from fengshen_activity_trace import ActivityTraceCache
                        self.client = client
                        self.log = lane_log
                        self.auth = LockedAuth(auth)
                        self.activity_cache = activity_cache if activity_cache is not None else ActivityTraceCache()
                        self._daily = DailyHttpCollector(client, log=lane_log)
                        self._reports = ReportHttpCollector(client, log=lane_log)
                        self._riders = RiderHttpCollector(client, log=lane_log, cancelled=cancelled, auth=self.auth)
                        from fengshen_merchant_exports import MerchantCollector
                        self._merchant = MerchantCollector(
                            client,
                            log=lane_log,
                            shared_templates=self.activity_cache.templates,
                            enrichment_ctx=self.activity_cache.enrichment_ctx,
                            activity_cache=self.activity_cache,
                        )

                    def lanes(self, count):
                        while len(runners) < count:
                            extra = FengshenHttpClient(client.storage_state(), cancelled=cancelled)
                            clients.append(extra)
                            extra_auth = HTTPAuth(extra, BROKER, cancelled, lane_log,
                                                  wait_export_indefinitely=config.get('task_kind') == 'payroll_source',
                                                  wait_login_indefinitely=config.get('task_kind') == 'payroll_source',
                                                  owner=config.get('owner'))
                            extra.auth_handler = lambda extra=extra: refresh_lane(extra)
                            runners.append(HTTPRunner(extra, extra_auth, activity_cache=self.activity_cache))
                        return runners[:count]

                    @contextmanager
                    def capture(self):
                        messages = []
                        previous = getattr(lane_local, "buffer", None)
                        lane_local.buffer = messages
                        try:
                            yield messages
                        finally:
                            lane_local.buffer = previous

                    def batch_detail(self, plans, root, account_paths=None, rider_info_paths=None,
                                     failed_cities=None, skip_detail=False):
                        from batch_detail import collect_batch_detail
                        return collect_batch_detail(self.client, self._riders, plans, root, lane_log, cancelled,
                                                    account_paths, rider_info_paths, failed_cities=failed_cities,
                                                    skip_detail=skip_detail)

                    def merchant_source(self,kind,raw,start,end,resume=None,**scope):return self._merchant.collect(kind,raw,start,end,resume,**scope)
                    def daily(self, plan, raw, selected):
                        return self._daily.daily(plan, raw, selected)

                    def resume_daily(self, plan, raw, selected, source_dir):
                        return self._daily.resume_daily(plan, raw, selected, source_dir)

                    def monthly(self, plan, raw):
                        return self._reports.monthly(plan, raw)

                    def orders(self, plan, raw, selected):
                        return self._reports.orders(plan, raw, selected)

                    def waybills_created(self, plan, raw, *, all_city_send=False):
                        self.client.select_city(plan.agency_id)
                        return self._reports.waybills_created(plan, raw, all_city_send=all_city_send)

                    def orders_batch(self, plan, raw, selected):
                        return self._reports.orders(plan, raw, selected, allow_existing_batches=True)

                    def orders_stream(self, plan, raw, selected, segments):
                        from fengshen_http_reports import DEFAULT_ORDER_EXPORT_CONCURRENCY
                        return self._reports.orders_stream(
                            plan, raw, selected, segments,
                            concurrency=config.get("order_export_concurrency",
                                                   DEFAULT_ORDER_EXPORT_CONCURRENCY))

                    def resume_orders(self, plan, raw, selected, source_dir):
                        return self._reports.resume_orders(plan, raw, selected, source_dir)

                    def rider_source(self, plan, raw, kind):
                        self.client.select_city(plan.agency_id)
                        return self._riders.rider_source(plan, raw, kind)

                    def goods_rent(self, plan, raw):
                        self.client.select_city(plan.agency_id)
                        return self._riders.goods_rent(plan, raw)

                    def salary_plan_binding(self, plan, raw):
                        self.client.select_city(plan.agency_id)
                        return self._riders.salary_plan_binding(plan, raw)

                    def rider_activity_detail(self, plan, raw):
                        self.client.select_city(plan.agency_id)
                        board = self.activity_cache.get_board_client(self.client, lane_log)
                        return board.collect_workbook(
                            raw,
                            city=plan.city,
                            agency_id=plan.agency_id,
                            start=plan.start,
                            end=plan.end,
                            all_months=(config.get("invitation_all_months") is True),
                            include_separation=separation_filter.filter_direction(config),
                            cache=self.activity_cache,
                        )

                    def resume_detail(self, plan, raw, source_dir):
                        self.client.select_city(plan.agency_id)
                        return self._riders.resume_detail(plan, raw, source_dir)

                runner = HTTPRunner(client, auth)
                runners.append(runner)
                yield runner
            except Exception as exc:
                failure = _failure(exc, "collect")
                if not bypass_broker_op:
                    if cancelled.is_set():
                        # 取消任务（含导出短信验证取消）不应把已保存的登录态标记为退出。
                        saved = BROKER.vault.path.exists()
                        BROKER.update("saved" if saved else "signed_out",
                                      "下载任务已取消，已保存会话仍有效" if saved else str(failure))
                    else:
                        BROKER.update("error", str(failure))
                raise failure from None
            finally:
                for item in clients:
                    item.close()
    finally:
        if not shared_collection:
            COLLECTION_LOCK.release()


def _download_file(manifest, raw, dataset, plan):
    if not isinstance(manifest, dict) or manifest.get("status") != "success" or manifest.get("dataset") != dataset:
        raise BillCollectionError("平台下载未成功，未发布文件")
    request = MonthlyBillRequest(plan.month) if dataset == "rider_monthly" else plan
    if (manifest.get("agency_id") != plan.agency_id or manifest.get("start") != request.start
            or manifest.get("end") != request.end):
        raise BillCollectionError("下载结果的城市或日期范围不一致")
    files = manifest.get("files")
    if not isinstance(files, list) or len(files) != 1 or not isinstance(files[0], dict):
        raise BillCollectionError("平台返回的下载文件数量异常")
    info = files[0]
    base = Path(raw).resolve()
    if not isinstance(info.get("path"), str):
        raise BillCollectionError("下载文件路径无效")
    file = (base / info["path"]).resolve()
    if not file.is_relative_to(base) or not file.is_file():
        raise BillCollectionError("下载文件不属于本次任务")
    if info.get("bytes") != file.stat().st_size or info.get("sha256") != _hash(file):
        raise BillCollectionError("下载文件完整性校验失败")
    return file


_ORIG_SHUTIL_COPY2 = shutil.copy2


def _hash(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _copy_and_hash(source, target, chunk_size=4 * 1024 * 1024):
    source, target = Path(source), Path(target)
    digest = hashlib.sha256()
    written = 0
    with source.open("rb") as src, target.open("wb") as dst:
        while True:
            chunk = src.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
            dst.write(chunk)
            written += len(chunk)
    shutil.copystat(source, target)
    return written, digest.hexdigest()


def _rider_source_file(info, raw, kind, plan):
    """Require the adapter's exact city/period and validated file receipt."""
    if (not isinstance(info, dict) or info.get("dataset") != kind
            or info.get("status") not in ("validated", "empty") or info.get("scope") != "target_city"
            or info.get("agency_id") != plan.agency_id or info.get("city") != plan.city
            or info.get("start") != plan.start or info.get("end") != plan.end
            or (kind == "receive_account" and info.get("month") != plan.month)):
        raise BillCollectionError("骑手资料的城市、日期或校验状态不一致，未发布文件")
    name = info.get("path")
    if not isinstance(name, str):
        raise BillCollectionError("骑手资料文件路径无效")
    relative = Path(name)
    base = Path(raw).resolve()
    candidate = base / relative
    source = candidate.resolve()
    if (relative.is_absolute() or relative.drive or ".." in relative.parts or candidate.is_symlink()
            or not source.is_relative_to(base) or not source.is_file()
            or source.suffix.lower() not in (".csv", ".xlsx")):
        raise BillCollectionError("骑手资料文件归属或格式无效")
    if (type(info.get("rows")) is not int or info["rows"] < 0
            or (info["status"] == "empty") != (info["rows"] == 0)
            or info.get("bytes") != source.stat().st_size or info.get("sha256") != _hash(source)):
        raise BillCollectionError("骑手资料未通过完整性校验，未发布文件")
    return source


def _item_key(value):
    return tuple(value.get(key) for key in ("city", "dataset", "start", "end"))


_STAGE_TAGS = ('[等待登录]', '[等待验证]', '[验证未通过]', '[等待页面]', '[等待权限]',
               '[异步导出]', '[导出]', '[恢复列表]', '[恢复]', '[下载]', '[完成]', '[校验]', '[账单]')


def _progress_marker(message):
    """资料准备日志常带 [资料] 等外层标签，剥离后便于识别 [等待登录]/[下载] 等阶段标记。"""
    marker = str(message or '').lstrip()
    while marker.startswith('['):
        if marker.startswith(_STAGE_TAGS):
            break
        close = marker.find(']')
        if close < 0 or close > 24:
            break
        marker = marker[close + 1:].lstrip()
    return marker


def _requested_items(config):
    if 'xiaoxiang_abnormal_followup' in config['datasets']:
        return [{"city": ALL_CITIES, "dataset": kind, "start": config['start'], "end": config['end']}
                for kind in config['datasets']]
    items = [{"city": ALL_CITIES, "dataset": kind, "start": config['start'], "end": config['end']}
             for kind in config['datasets']
             if kind == 'abnormal_riders']
    for city in config["cities"]:
        for kind in config["datasets"]:
            if kind == 'abnormal_riders': continue
            periods = [(config["start"], config["end"])]
            if kind in MONTHLY_DATASETS:
                periods = [(MonthlyBillRequest(month).start, MonthlyBillRequest(month).end) for month in config["months"]]
            elif kind in ('payment_binding', 'abnormal_followup', 'deduction_rebind'):
                from binding_download import month_periods
                periods = [(first, last) for _, first, last in month_periods(config['start'], config['end'])]
            items.extend({"city": city, "dataset": kind, "start": first, "end": last} for first, last in periods)
    retries = config.get("retry_items")
    if not retries:
        # 未指定分项重试范围（None 或空列表）时执行全部请求项。
        return items
    allowed = {_item_key(value) for value in items}
    if (not isinstance(retries, list) or not retries
            or any(not isinstance(value, dict) or set(value) != {"city", "dataset", "start", "end"}
                   or any(not isinstance(part, str) for part in value.values()) for value in retries)):
        raise BillCollectionError("分项重试范围无效，未提交导出")
    keys = [_item_key(value) for value in retries]
    if len(keys) != len(set(keys)) or not set(keys).issubset(allowed):
        raise BillCollectionError("分项重试城市、资料或业务周期不符，未提交导出")
    selected = [value for value in items if _item_key(value) in set(keys)]
    # 生成表重试时自动补回来源资料，避免只有生成项而无依赖。
    chosen = {_item_key(value) for value in selected}
    for generator, dependencies in GENERATOR_DEPENDENCIES.items():
        if any(value['dataset'] == generator for value in selected):
            deps = followup_dependencies(config.get('followup_mode')) if generator == 'abnormal_followup' else dependencies
            selected.extend(value for value in items
                            if value['dataset'] in deps and _item_key(value) not in chosen)
            chosen = {_item_key(value) for value in selected}
    return selected


@profiled('download_task', 1, 'run_dir')
def execute_downloads(config, run_dir, log, cancelled, update_item, runner_factory=None):
    """Execute selected city/data pairs; a failed pair never publishes files."""
    if config.get('payroll_unified') and config.get('task_kind')=='payroll_source':
        from payroll_unified_download import execute
        return execute(config,run_dir,log,cancelled,update_item,runner_factory)
    root = Path(run_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    config = dict(config)
    primary_datasets = set(config.get('datasets', ()))
    config['datasets'] = expand_followup_datasets(config.get('datasets', ()), config.get('followup_mode'))
    selected = set(config['datasets'])
    auto_dependency_datasets = frozenset(
        dep
        for generator, deps in GENERATOR_DEPENDENCIES.items()
        if generator in selected
        for dep in (followup_dependencies(config.get('followup_mode')) if generator == 'abnormal_followup' else deps)
        if dep not in primary_datasets or generator in primary_datasets
    )
    mapping = cities() if config.get('merchant_by_city') or any(kind not in MDR_DATASETS and kind not in MERCHANT_DATASETS and kind not in ('abnormal_riders', 'xiaoxiang_abnormal_followup', BAIZE_DATASET, RIDER_DAILY_DATASET, XIAOXIANG_RIDER_MONTHLY_DATASET, RIDER_ARCHIVE_DATASET, RIDER_ORDER_DETAIL_DATASET, XIAOXIANG_ATTENDANCE_DATASET, XIAOXIANG_PENALTY_DATASET, XIAOXIANG_PENALTY_RAW_DATASET, *XIAOXIANG_ACTIVITY_DATASETS)
                              for kind in selected) else {}
    requested = _requested_items(config)
    if config.get('payroll_agencies'):
        if config.get('task_kind') != 'payroll_source':
            raise ValidationError('合作商范围只能用于核算资料任务')
        from deduction_stations import _fengshen_client
        from fengshen_http import AGENCIES_URL
        client = _fengshen_client()
        try:
            authorized = client.request_json('GET', AGENCIES_URL)['data']
        finally:
            client.close()
        for city, agency in config['payroll_agencies'].items():
            if city not in config['cities'] or not any(str(r.get('agencyId')) == str(agency) and r.get('agencyCityName') == city and r.get('agencySubTypeName') in ('物流服务商','物流合作商') for r in authorized):
                raise ValidationError('取分离合作商不属于当前账号及本次城市')
            mapping[city] = str(agency)
    baize_only = selected == {BAIZE_DATASET}
    blue_only = all(value['dataset'] in MDR_DATASETS
                    or value['dataset'] == 'abnormal_riders'
                    for value in requested)
    requested_keys = {_item_key(value) for value in requested}
    resume_from = config.get("resume_detail_from")
    resume_source = config.get("resume_detail_source_dir")
    resume_sources = config.get("resume_detail_sources", {})
    resume_daily_sources = config.get("resume_daily_sources", {})
    resume_order_sources = config.get("resume_order_sources", {})
    resume_waybill_sources = config.get("resume_waybill_sources", {})
    if resume_from is not None and (not isinstance(resume_from, str) or not re.fullmatch(r"[0-9a-f]{32}", resume_from)
                                   or selected != {"rider_detail"} or len(config["cities"]) != 1):
        raise BillCollectionError("原明细任务恢复范围无效，未重新提交导出")
    if resume_source is not None and (not isinstance(resume_source, str) or not Path(resume_source).is_absolute()
                                     or selected != {"rider_detail"} or len(config["cities"]) != 1):
        raise BillCollectionError("原明细任务恢复路径或范围无效，未重新提交导出")
    if (not isinstance(resume_sources, dict)
            or any(not isinstance(city, str) or not isinstance(path, str) or not Path(path).is_absolute()
                   or not any(value["city"] == city and value["dataset"] == "rider_detail" for value in requested)
                   for city, path in resume_sources.items())):
        raise BillCollectionError("原明细分城市恢复范围无效，未重新提交导出")
    if (not isinstance(resume_daily_sources, dict)
            or any(not isinstance(city, str) or not isinstance(path, str) or not Path(path).is_absolute()
                   or not any(value["city"] == city and value["dataset"] in ("delivery_fee", "penalty")
                              for value in requested)
                   for city, path in resume_daily_sources.items())):
        raise BillCollectionError("原日账单分城市恢复范围无效，未重新提交导出")
    if (not isinstance(resume_order_sources, dict)
            or any(not isinstance(city, str) or not isinstance(path, str) or not Path(path).is_absolute()
                   or not any(value["city"] == city and value["dataset"] in ("fraud", "problem") for value in requested)
                   for city, path in resume_order_sources.items())):
        raise BillCollectionError("原运单分城市恢复范围无效，未重新提交导出")
    if (not isinstance(resume_waybill_sources, dict)
            or any(not isinstance(city, str) or not isinstance(path, str) or not Path(path).is_absolute()
                   or not any(value["city"] == city and value["dataset"] == "delivery_waybill"
                              for value in requested)
                   for city, path in resume_waybill_sources.items())):
        raise BillCollectionError("原运单原始资料恢复范围无效，未重新提交导出")
    files, results, active, step_created = [], [], [], []
    phases, context = {}, {}
    current_phase = "preparing"
    run_phase_state = None

    def item(city, kind, first=None, last=None):
        return {"city": city, "dataset": kind, "start": first or config["start"], "end": last or config["end"]}

    def entries(items, status, error=None, phase=None, staged=None, **extra):
        values = []
        for value in items:
            entry = {**value, "status": status, "phase": phase or current_phase, **extra}
            if error:
                entry["error"] = error
            if staged is not None:
                visible_files = [info for info in staged
                                 if not info.get("record_hidden") and _item_key(info) == _item_key(value)]
                if not visible_files:
                    visible_files = [info for info in staged if _item_key(info) == _item_key(value)]
                entry["files"] = visible_files
            values.append(entry)
        return values

    def send(values, record=True):
        for entry in values:
            phases[_item_key(entry)] = (entry["phase"], entry["status"])
            if record and entry["status"] in ("success", "error", "cancelled"):
                results.append(entry)
            update_item(entry)

    def update(items, status, error=None, phase=None, **extra):
        send(entries(items, status, error, phase, **extra))

    def pending():
        finished = {_item_key(value) for value in results}
        return [value for value in requested if _item_key(value) not in finished]

    def set_phase(phase, status="running"):
        nonlocal current_phase, run_phase_state
        transition(phase)
        current_phase = phase
        if not active:
            if run_phase_state != (phase, status):
                update_item({"status": status, "phase": phase, "_run_event": True})
                run_phase_state = (phase, status)
            return
        targets = active
        changed = [value for value in targets if phases.get(_item_key(value)) != (phase, status)]
        if changed:
            update(changed, status, phase=phase)

    def progress_log(message, *args, **kwargs):
        if isinstance(message, str):
            marker = _progress_marker(message)
            if marker.startswith('[等待登录]'):
                set_phase('waiting_login', 'waiting_login')
            elif marker.startswith(("[等待验证]", "[验证未通过]", "[等待页面]")):
                set_phase("waiting_manual", "waiting_login")
            elif marker.startswith("[等待权限]"):
                set_phase("waiting_login", "waiting_login")
            elif marker.startswith(("[异步导出]", "[导出]", "[恢复列表]", "[恢复]")):
                set_phase("waiting_export")
            elif marker.startswith("[下载]"):
                set_phase("downloading")
            elif marker.startswith(("[完成]", "[校验]")):
                set_phase("validating")
            elif marker.startswith("[账单]") and "提交导出" in message:
                set_phase("submitting")
        log(message, *args, **kwargs)

    def checkpoint_manifest(next_results=None, next_files=None):
        atomic_json(root / "manifest.json", {
            "config": {key: value for key, value in config.items()
                       if key not in ("owner", "resume_detail_source_dir", "resume_detail_sources", "resume_daily_sources", "resume_order_sources", "resume_waybill_sources", "resume_binding_materials", "resume_lanorange_sources",'resume_merchant_sources')},
            "items": results if next_results is None else next_results,
            "files": files if next_files is None else next_files, "payroll_executed": False})

    def failure_context(exc):
        detail = {"failure_phase": current_phase, "submission_state": "unknown"}
        if context.get('kind') == RIDER_DAILY_DATASET or context.get('kind') == RIDER_ARCHIVE_DATASET \
                or context.get('kind') in (RIDER_ORDER_DETAIL_DATASET, XIAOXIANG_ATTENDANCE_DATASET):
            # Board analytics is a read-only query followed by local XLSX
            # generation, never an asynchronous platform export submission.
            detail['submission_state'] = 'not_submitted'
        if context.get('kind')==INVITATIONS:detail['submission_state']='not_submitted'
        diagnostics = getattr(exc, "diagnostics", {})
        if isinstance(diagnostics, dict):
            if diagnostics.get("phase") in ("browser_launch", "session_restore", "page_create", "window_conceal", "navigation", "auth_check"):
                detail["submission_state"] = "not_submitted"
            for field, allowed in (("failure_phase", PHASES), ("submission_state", SUBMISSION_STATES)):
                if isinstance(diagnostics.get(field), str) and diagnostics[field] in allowed:
                    detail[field] = diagnostics[field]
        for field, allowed in (("failure_phase", PHASES), ("submission_state", SUBMISSION_STATES)):
            value = getattr(exc, "download_" + field, None)
            if isinstance(value, str) and value in allowed:
                detail[field] = value
        raw = context.get("raw")
        if isinstance(raw, Path) and context.get('kind') == BAIZE_DATASET:
            receipt = raw / 'http_submission.json'
            if receipt.exists():
                try:
                    proof = json.loads(receipt.read_text(encoding='utf-8'))
                    detail['submission_state'] = proof.get('submission_state') if proof.get('submission_state') in SUBMISSION_STATES else 'unknown'
                except (OSError, ValueError, AttributeError):
                    detail['submission_state'] = 'unknown'
            else:
                detail['submission_state'] = 'not_submitted'
        if isinstance(raw, Path):
            failure = raw / "source_failure.json"
            try:
                if failure.is_symlink() or not failure.resolve().is_relative_to(root) or not 0 < failure.stat().st_size <= 128 * 1024:
                    raise ValueError()
                proof = json.loads(failure.read_text(encoding="utf-8"))
                if proof.get("kind") != context.get("kind"):
                    raise ValueError()
                for field, allowed in (("failure_phase", PHASES), ("submission_state", SUBMISSION_STATES)):
                    if isinstance(proof.get(field), str) and proof[field] in allowed:
                        detail[field] = proof[field]
            except (OSError, ValueError, TypeError, AttributeError):
                pass
        if context.get("resuming") and detail["submission_state"] == "not_submitted":
            detail["submission_state"] = "unknown"
        return detail

    def publish(path, directory, description):
        set_phase("publishing")
        path = Path(path).resolve()
        name = description.get("filename")
        if name is None:
            name = archive_filename(description["city"], description["dataset"], description["start"],
                                    description["end"], suffix=path.suffix,
                                    stamp=config.get("archive_created_at"),
                                    variant=(
                                        "系统合并" if description.get('delivery_kind') == 'system_merged'
                                        else "全城送" if description['dataset'] == 'delivery_waybill' and config.get('waybill_all_city_send')
                                        else None
                                    ),
                                    months=platform_months(config, description['dataset']))
        else:
            if (not isinstance(name, str) or Path(name).name != name
                    or Path(name).suffix.lower() != path.suffix.lower()
                    or any(char in name for char in '\r\n\x00')):
                raise BillCollectionError("归档文件名称无效")
            try:
                archive_component(Path(name).stem)
            except ValueError:
                raise BillCollectionError("归档文件名称含无效路径字符") from None
        if config.get('result_layout') == 2:
            from task_catalog import GENERATORS
            category = '来源' if config.get('task_kind') == 'generate' and description['dataset'] not in GENERATORS else '结果'
            directory = root / category / archive_component(description['city'])
        elif config.get('task_kind') == 'generate':
            from task_catalog import GENERATORS
            target_dataset = config.get('generation_target')
            is_target = (
                description['dataset'] == target_dataset
                if target_dataset
                else description['dataset'] in GENERATORS
            )
            if not is_target:
                city_raw = str(description.get('city') or '').strip()
                city_folder = (
                    '公共资料'
                    if not city_raw or city_raw in (ALL_CITIES, '全量', '多城市', '多城市汇总')
                    else archive_component(city_raw)
                )
                directory = root / '下载清单' / city_folder
        target = (Path(directory) / name).resolve()
        if not path.is_relative_to(root) or not target.is_relative_to(root) or not path.is_file():
            raise BillCollectionError("输出文件路径无效")
        # 与 download_jobs._file_entry 共用范围/周期口径，规则漂移在发布时即失败。
        from download_jobs import delivery_scope_error
        scope_error = delivery_scope_error(description, config, target.suffix)
        if scope_error:
            raise BillCollectionError(scope_error)
        _checkpoint(cancelled)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() or target.is_symlink():
            raise BillCollectionError("同名归档文件已存在，未覆盖原文件")
        separation = None
        projection = None
        price_filter = None
        derived = None
        include = separation_filter.filter_direction(config)
        pre_formatted = bool(description.get('pre_formatted'))
        is_formatted_rider_monthly = (
            description['dataset'] == 'rider_monthly'
            and not pre_formatted
            and description.get('artifact_role') != 'summary'
            and not (
                description['dataset'] in auto_dependency_datasets
                and 'abnormal_followup' not in config.get('datasets', ())
            )
        )
        if (description['dataset'] in separation_filter.COLUMNS and include is not None
                and not pre_formatted and not is_formatted_rider_monthly):
            # 新选项仅在勾选排除时过滤；不勾选保留全量。历史任务沿用原方向。
            if path == target:
                raise BillCollectionError("取分离过滤不能就地覆盖原文件")
            filtered_path, separation = separation_filter.filter_table(
                path, description['dataset'], include, path.parent,
                skip_unchanged=True)
            if filtered_path != path:
                derived = filtered_path
                path = filtered_path
            progress_log(f"[过滤] {description['city']} {description['dataset']} 取分离站点过滤"
                         f"（{'仅保留' if include else '排除'}）："
                         f"{separation['rows_before']} → {separation['rows_after']} 行")
        if description['dataset'] == 'rider_detail' and not pre_formatted:
            # 成品按业务口径保留 17 列并统一日期格式；原始资料保留平台全列。
            if path == target:
                raise BillCollectionError("骑手数据明细格式化不能就地覆盖原文件")
            from download_pipeline import reserve_local_work
            reserve_local_work()
            path = format_rider_detail_csv(
                path, path.parent / ('.格式化_' + uuid.uuid4().hex + '.csv'))
            if derived is not None and derived != path:
                derived.unlink(missing_ok=True)
            derived = path
            progress_log(f"[格式化] {description['city']} 骑手数据明细："
                         "保留 17 列并统一日期格式")
        if is_formatted_rider_monthly:
            # 单次流式完成：calamine 读一次 -> 内存取分离过滤 -> 内存活动核对 -> xlsxwriter 一次写完。
            if path == target:
                raise BillCollectionError("骑手月度账单格式化不能就地覆盖原文件")
            from download_pipeline import reserve_local_work
            from fengshen_activity_trace import format_and_enrich_rider_monthly_fast
            reserve_local_work()
            trace_ctx = description.pop('_activity_trace', None) or {}
            out_path = path.parent / ('.格式化_' + uuid.uuid4().hex + '.xlsx')
            fast_res = format_and_enrich_rider_monthly_fast(
                path,
                out_path,
                city=trace_ctx.get('city') or description['city'],
                agency_id=trace_ctx.get('agency_id'),
                month=trace_ctx.get('month'),
                client=trace_ctx.get('client'),
                include_separation=include,
                cache=trace_ctx.get('cache'),
                log=progress_log,
            )
            if fast_res.get('separation') is not None:
                separation = fast_res['separation']
                progress_log(
                    f"[过滤] {description['city']} {description['dataset']} 取分离站点过滤"
                    f"（{'仅保留' if include else '排除'}）："
                    f"{separation['rows_before']} → {separation['rows_after']} 行"
                )
            path = out_path
            if derived is not None and derived != path:
                derived.unlink(missing_ok=True)
            derived = path
            progress_log(f"[格式化] {description['city']} 骑手月度账单："
                         "删除前置说明行并统一成品样式")
        else:
            description.pop('_activity_trace', None)
        try:
            if path != target:
                step_created.append(target)
                if config.get('result_layout') == 3 and description['dataset'] in ('payment_binding','abnormal_followup','abnormal_riders','invitation_summary','deduction_rebind'):
                    source_size, source_hash = path.stat().st_size, _hash(path)
                    os.replace(path,target)
                    target_hash = source_hash
                elif shutil.copy2 is _ORIG_SHUTIL_COPY2:
                    # Stream-hash source during copy (saves 1 full read of source) and verify written target.
                    source_size, source_hash = _copy_and_hash(path, target)
                    target_hash = _hash(target)
                else:
                    source_size, source_hash = path.stat().st_size, _hash(path)
                    shutil.copy2(path, target)
                    target_hash = _hash(target)
            else:
                source_size, source_hash = path.stat().st_size, _hash(path)
                target_hash = source_hash
            if target.stat().st_size != source_size or target_hash != source_hash:
                raise BillCollectionError("归档成品与已校验原文件不一致，未发布文件")
            skip_reformat = (
                bool(description.get('skip_excel_format'))
                or bool(config.get('_payroll_child_internal'))
                or description['dataset'] in NATIVE_FORMATTED_DATASETS
                or description['dataset'] in auto_dependency_datasets
            )
            if target.suffix.lower() == '.xlsx' and not skip_reformat:
                from excel_formatter import format_workbook
                format_workbook(target, log=progress_log, cancelled=lambda: _checkpoint(cancelled))
                source_size = target.stat().st_size
                target_hash = _hash(target)
        finally:
            if derived is not None and derived != target:
                derived.unlink(missing_ok=True)
        return {**description, "name": target.name, "relative_path": str(target.relative_to(root)),
                "bytes": source_size, "sha256": target_hash,
                **({"separation_filter": separation} if separation else {}),
                **({"archive_projection": projection} if projection else {}),
                **({"price_filter": price_filter} if price_filter else {})}

    def auth_status(status):
        state = status.get("state")
        if state == "waiting_collection":
            set_phase("waiting_collection")
        elif state in ("waiting_login", "login_required", "sms_sent"):
            set_phase("waiting_login", "waiting_login")
        elif state in ("manual_required", "waiting_manual"):
            set_phase("waiting_manual", "waiting_login")
        elif state == "ready":
            set_phase("preparing")

    def run_step(items, operation):
        active[:] = items
        step_created.clear()
        context.clear()
        _checkpoint(cancelled)
        step_started = time.time()
        set_phase("preparing")
        committed = False
        try:
            staged = operation()
            _checkpoint(cancelled)
            is_xiaoxiang_multi_city = (
                len(items) == 1
                and items[0].get('dataset') == 'xiaoxiang_abnormal_followup'
                and isinstance(staged, list)
                and len(staged) > 0
                and all(isinstance(v, dict) and v.get('dataset') == 'xiaoxiang_abnormal_followup' for v in staged)
            )
            if (not isinstance(staged, list)
                    or (not is_xiaoxiang_multi_city
                        and {_item_key(value) for value in staged} != {_item_key(value) for value in items})):
                raise BillCollectionError("分项文件清单与本次业务范围不一致，未发布文件")
            warning = next((info.get("warning") for info in staged
                            if isinstance(info, dict) and info.get("warning")), None)
            extra = {"submission_state": "submitted"} if context.get("resuming") else {}
            extra["elapsed_seconds"] = round(max(0.0, time.time() - step_started), 2)
            if warning:
                extra["warning"] = warning
            published_files = [info for info in staged if not (isinstance(info, dict) and info.get("empty_no_file"))]
            completed = entries(items, "success", phase="completed", staged=published_files, **extra)
            # This durable checkpoint precedes every success/file callback.
            checkpoint_manifest(results + completed, files + published_files)
            files.extend(published_files)
            committed = True
            try:
                send(completed)
            except Exception as exc:
                # Published files and the checkpoint are already durable. Keep
                # the in-memory success ledger complete so later checkpoints do
                # not drop the rest of this group, and continue other steps.
                recorded = {_item_key(entry) for entry in results}
                results.extend(entry for entry in completed if _item_key(entry) not in recorded)
                try:
                    log("已发布文件的状态回写未完成（" + type(exc).__name__ + "），文件已按清单保留")
                except Exception:
                    pass
        except Exception as exc:
            if committed:
                # Unexpected post-publication failures stay recoverable from the
                # manifest; status callbacks are already handled above.
                raise
            for created in step_created:
                try:
                    created.unlink(missing_ok=True)
                except OSError:
                    pass
            if cancelled.is_set():
                update(items, "cancelled", phase="failed", **failure_context(exc))
                raise DownloadCancelled("下载任务已取消") from None
            if not isinstance(exc, BillCollectionError):
                import sys, traceback
                print(
                    f"[download_service] run_step unexpected {type(exc).__name__} on "
                    f"{[it.get('dataset') for it in items]}: {exc}\n{traceback.format_exc()}",
                    file=sys.stderr,
                    flush=True,
                )
            message = str(_failure(exc, "collect"))
            log(message)
            update(items, "error", message, phase="failed", **failure_context(exc))
        finally:
            active.clear()
            if not committed:
                checkpoint_manifest()

    def run_prepare(items, operation):
        # 与 run_step 相同的分项失败语义，但只采集资料不发布文件，
        # 供生成阶段移交后台并行执行。
        active[:] = items
        step_created.clear()
        context.clear()
        _checkpoint(cancelled)
        set_phase("preparing")
        try:
            operation()
            _checkpoint(cancelled)
        except Exception as exc:
            for created in step_created:
                try:
                    created.unlink(missing_ok=True)
                except OSError:
                    pass
            if cancelled.is_set():
                update(items, "cancelled", phase="failed", **failure_context(exc))
                raise DownloadCancelled("下载任务已取消") from None
            if not isinstance(exc, BillCollectionError):
                import sys, traceback
                print(
                    f"[download_service] run_prepare unexpected {type(exc).__name__} on "
                    f"{[it.get('dataset') for it in items]}: {exc}\n{traceback.format_exc()}",
                    file=sys.stderr,
                    flush=True,
                )
            message = str(_failure(exc, "collect"))
            log(message)
            update(items, "error", message, phase="failed", **failure_context(exc))
            checkpoint_manifest()
        finally:
            active.clear()

    @contextmanager
    def managed_runner():
        if baize_only or 'xiaoxiang_abnormal_followup' in selected:
            yield None
            return
        if all(value['dataset'] in MDR_DATASETS
               or value['dataset'] == 'abnormal_riders'
               for value in requested):
            yield None
            return
        if requested and all(value['dataset'] == 'payment_binding' and
                             config.get('resume_binding_materials', {}).get(value['city'] + '|' + value['start'][:7])
                             for value in requested):
            yield None
            return
        entered = False
        enrichment_ctx = None
        try:
            with (runner_factory or _open_runner)(config, progress_log, cancelled, auth_status) as runner:
                entered = True
                if (
                    runner is not None
                    and getattr(runner, "activity_cache", None) is not None
                    and (selected & {"rider_monthly", INVITATIONS, OFFLINE_REFERRALS_DATASET})
                ):
                    from fengshen_invite_enrichment import InviteEnrichmentContext

                    city_pairs = [
                        (c, mapping[c]) for c in config.get("cities", ()) if c in mapping
                    ]
                    enrichment_ctx = InviteEnrichmentContext(
                        client=getattr(runner, "client", None),
                        riders_collector=getattr(runner, "_riders", None),
                        city_agency_pairs=city_pairs,
                        root=root,
                        log=progress_log,
                        cancelled=cancelled,
                    )
                    runner.activity_cache.enrichment_ctx = enrichment_ctx
                    if getattr(runner, "_merchant", None) is not None:
                        runner._merchant.enrichment_ctx = enrichment_ctx
                    if len(city_pairs) >= 2 or "rider_monthly" in selected or INVITATIONS in selected or OFFLINE_REFERRALS_DATASET in selected:
                        enrichment_ctx.start_lanorange_prefetch()
                yield runner
        except Exception as exc:
            if not entered:
                update(pending(), "cancelled" if cancelled.is_set() else "error", str(_failure(exc, "collect")),
                       phase="failed", failure_phase=current_phase, submission_state="not_submitted")
                checkpoint_manifest()
            if not cancelled.is_set() or not entered:
                raise
            # A cancellation after earlier steps retains their validated files.
        finally:
            if enrichment_ctx is not None:
                enrichment_ctx.close()

    if 'xiaoxiang_abnormal_followup' in selected:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        from binding_sources_http import BindingSources
        from lanorange_mdr_download import collect as mdr_collect
        from xiaoxiang_abnormal_followup import generate_xiaoxiang_abnormal_followup
        from xiaoxiang_board import generate_rider_daily, generate_rider_daily_range
        from xiaoxiang_rider_archive import generate_rider_archive

        source_paths = {}
        gen_items = []
        source_items = []
        for description in requested:
            if description['dataset'] == 'xiaoxiang_abnormal_followup':
                gen_items.append(description)
            else:
                source_items.append(description)

        proj_code = None
        if any(desc['dataset'] in MDR_DATASETS for desc in source_items):
            try:
                import lanorange_mdr_directory as _mdr_dir
                _dir_data = _mdr_dir.load(progress_log, cancelled)
                for _proj in _dir_data.get('projects') or []:
                    pname = str(_proj.get('name') or '')
                    if _proj.get('code') and ('小象超市' in pname or '小象' in pname):
                        proj_code = _proj['code']
                        break
            except Exception:
                pass

        def _fetch_source(description):
            ds_key = description['dataset']
            _checkpoint(cancelled)
            if ds_key in (RIDER_ARCHIVE_DATASET, RIDER_DAILY_DATASET):
                directory = root / '小象灯塔来源' / ds_key
                directory.mkdir(parents=True, exist_ok=True)
                if ds_key == RIDER_ARCHIVE_DATASET:
                    wb_path = generate_rider_archive(directory, log=progress_log, cancelled=cancelled)
                else:
                    if description['start'] == description['end']:
                        wb_path = generate_rider_daily(description['start'], directory,
                                                       log=progress_log, cancelled=cancelled)
                    else:
                        wb_path = generate_rider_daily_range(description['start'], description['end'], directory,
                                                             log=progress_log, cancelled=cancelled)
                return directory, wb_path
            if ds_key in MDR_DATASETS:
                directory = mdr_source_directory(root, ALL_CITIES, ds_key)
                directory.mkdir(parents=True, exist_ok=True)
                months = (config.get('lanorange_months') or config.get('months') or None) if (
                    ds_key in MDR_MONTH_DATASETS or ds_key in MDR_PRICE_DATASETS
                ) else None
                wb_path = mdr_collect(ds_key, directory, progress_log, cancelled,
                                      city=ALL_CITIES, project_code=proj_code, months=months)
                if wb_path is None:
                    raise BillCollectionError(f"新蓝橙{DATASETS.get(ds_key, ds_key)}无有效数据")
                return directory, wb_path
            if ds_key == BAIZE_DATASET:
                raw = root / 'baize_source'
                wb_path = BindingSources(
                    raw, progress_log, cancelled,
                    required_account_type='xiaoxiang',
                    ignore_run_id=config.get('_run_id'),
                    use_shared_cache=True,
                ).employees()
                return raw / 'baize', wb_path
            raise BillCollectionError(f"不支持的依赖来源：{ds_key}")

        # 6 项源表分属小象灯塔/新蓝橙/商翼独立只读接口，并发拉取后在主线程串行 publish 与回写状态，避免闭包竞态。
        if len(source_items) > 1:
            with ThreadPoolExecutor(max_workers=min(6, len(source_items))) as pool:
                future_map = {pool.submit(_fetch_source, desc): desc for desc in source_items}
                for fut in as_completed(future_map):
                    description = future_map[fut]
                    ds_key = description['dataset']
                    def _publish_fetched(fut=fut, description=description, ds_key=ds_key):
                        raw_dir, wb_path = fut.result()
                        context.update(raw=raw_dir, kind=ds_key)
                        info = publish(wb_path, root, description)
                        source_paths[ds_key] = (root / info['relative_path']).resolve()
                        return [info]
                    run_step([description], _publish_fetched)
        else:
            for description in source_items:
                ds_key = description['dataset']
                def _single_fetch(description=description, ds_key=ds_key):
                    raw_dir, wb_path = _fetch_source(description)
                    context.update(raw=raw_dir, kind=ds_key)
                    info = publish(wb_path, root, description)
                    source_paths[ds_key] = (root / info['relative_path']).resolve()
                    return [info]
                run_step([description], _single_fetch)

        for gen_desc in gen_items:
            def _gen_xx_followup(gen_desc=gen_desc):
                missing = [k for k in XIAOXIANG_FOLLOWUP_DEPENDENCIES if k not in source_paths]
                if missing:
                    raise BillCollectionError(
                        '小象异常骑手跟进缺少来源资料：' + '、'.join(DATASETS.get(k, k) for k in missing))
                generated_dir = root / '小象异常跟进成品'
                generated_dir.mkdir(parents=True, exist_ok=True)
                context.update(raw=generated_dir, kind='xiaoxiang_abnormal_followup')
                set_phase('generating')
                month_key = gen_desc['start'][:7]
                outputs = generate_xiaoxiang_abnormal_followup(
                    source_paths, month_key, generated_dir,
                    selected_cities=config.get('cities'),
                    log=progress_log, cancelled=cancelled,
                    stamp=config.get('archive_created_at'),
                )
                published = []
                for out in outputs:
                    desc = {
                        **gen_desc,
                        'city': out['city'],
                        **({'artifact_role': out['artifact_role']} if out.get('artifact_role') else {}),
                    }
                    published.append(publish(out['path'], root, desc))
                return published
            run_step([gen_desc], _gen_xx_followup)
        return files

    if baize_only:
        from binding_sources_http import BindingSources
        # 白泽独立 HTTP 导出已由 download_jobs 的 'baize' 通道锁保证同平台互斥，不抢占全局 COLLECTION_LOCK，
        # 避免阻塞小象/蓝橙等无关平台并发采集。
        for description in requested:
            def baize_download(description=description):
                raw = root / 'baize_source'
                context.update(raw=raw / 'baize', kind=BAIZE_DATASET)
                source = BindingSources(
                    raw, progress_log, cancelled,
                    required_account_type=config.get('baize_account_type'),
                    ignore_run_id=config.get('_run_id'),
                    use_shared_cache=False, force_refresh=True,
                ).employees()
                return [publish(source, root, description)]
            run_step([description], baize_download)
        return files

    if selected and selected <= {RIDER_DAILY_DATASET, XIAOXIANG_RIDER_MONTHLY_DATASET, *DETAIL_DATASETS, RIDER_ARCHIVE_DATASET,
                                 RIDER_ORDER_DETAIL_DATASET, XIAOXIANG_ATTENDANCE_DATASET,
                                 XIAOXIANG_PENALTY_DATASET, XIAOXIANG_PENALTY_RAW_DATASET,
                                 *XIAOXIANG_ACTIVITY_DATASETS}:
        # 小象看板（知了）、灯塔通知附件、灯塔骑手档案与扣罚明细均为独立只读 HTTP 接口，已按各自平台通道锁隔离，无需抢全局 COLLECTION_LOCK。
        needs_collection_lock = not (selected <= {
            RIDER_DAILY_DATASET, XIAOXIANG_RIDER_MONTHLY_DATASET, RIDER_ARCHIVE_DATASET,
            RIDER_ORDER_DETAIL_DATASET, XIAOXIANG_ATTENDANCE_DATASET,
            XIAOXIANG_PENALTY_DATASET, XIAOXIANG_PENALTY_RAW_DATASET,
        })
        if needs_collection_lock:
            while not COLLECTION_LOCK.acquire(timeout=0.25):
                _checkpoint(cancelled)
                set_phase('waiting_collection')
        try:
            all_dates = config.get('xiaoxiang_all_dates') is True
            for description in requested:
                def rider_daily_download(description=description):
                    directory = root / '小象灯塔来源'
                    directory.mkdir(parents=True, exist_ok=True)
                    context.update(raw=directory, kind=description['dataset'])
                    from xiaoxiang_board import (generate_rider_daily, generate_rider_daily_range,
                                                 generate_rider_monthly, generate_detail)
                    if description['dataset'] == RIDER_DAILY_DATASET:
                        if description['start'] == description['end']:
                            workbook = generate_rider_daily(description['start'], directory,
                                                            log=progress_log, cancelled=cancelled)
                        else:
                            workbook = generate_rider_daily_range(description['start'], description['end'], directory,
                                                                  log=progress_log, cancelled=cancelled,
                                                                  all_dates=all_dates)
                    elif description['dataset'] == XIAOXIANG_RIDER_MONTHLY_DATASET:
                        workbook = generate_rider_monthly(description['start'], description['end'], directory,
                                                          log=progress_log, cancelled=cancelled)
                    elif description['dataset'] == RIDER_ARCHIVE_DATASET:
                        from xiaoxiang_rider_archive import generate_rider_archive
                        workbook = generate_rider_archive(directory, log=progress_log, cancelled=cancelled)
                    elif description['dataset'] in (RIDER_ORDER_DETAIL_DATASET, XIAOXIANG_ATTENDANCE_DATASET):
                        from xiaoxiang_notice_data import generate_notice_merge, _missing_text
                        coverage = {}
                        workbook = generate_notice_merge(description['dataset'], description['start'],
                                                         description['end'], directory,
                                                         log=progress_log, cancelled=cancelled,
                                                         all_dates=all_dates, coverage=coverage)
                        if isinstance(coverage.get('review_summary'), dict):
                            description['review_summary'] = coverage['review_summary']
                        missing = coverage.get('missing') or []
                        site_missing_count = int(coverage.get('site_missing_count') or 0)
                        invalid_att_count = int(coverage.get('invalid_attachment_count') or 0)
                        warn_parts = []
                        if missing and description['dataset'] == XIAOXIANG_ATTENDANCE_DATASET:
                            warn_parts.append('骑手出勤明细全局缺失 {} 天：{}'.format(
                                len(missing), _missing_text(missing, max_length=120)))
                        if site_missing_count > 0:
                            warn_parts.append('有 {} 个站点存在日期缺失（详见复核摘要）'.format(site_missing_count))
                        if invalid_att_count > 0:
                            warn_parts.append('有 {} 个通知附件因缺少关键列被跳过'.format(invalid_att_count))
                        if warn_parts:
                            description['warning'] = '；'.join(warn_parts)
                    elif description['dataset'] == XIAOXIANG_PENALTY_DATASET:
                        from xiaoxiang_penalty import generate_penalty_workbooks
                        summary_path, detail_path = generate_penalty_workbooks(
                            description['start'], description['end'], directory,
                            log=progress_log, cancelled=cancelled,
                            stamp=config.get('archive_created_at'),
                        )
                        summary_desc = {
                            **description,
                            'filename': summary_path.name,
                            'artifact_role': 'penalty_summary',
                        }
                        detail_desc = {
                            **description,
                            'filename': detail_path.name,
                            'artifact_role': 'penalty_detail',
                        }
                        return [publish(summary_path, root, summary_desc), publish(detail_path, root, detail_desc)]
                    elif description['dataset'] == XIAOXIANG_PENALTY_RAW_DATASET:
                        from xiaoxiang_penalty import generate_raw_penalty_workbook
                        workbook = generate_raw_penalty_workbook(
                            description['start'], description['end'], directory,
                            log=progress_log, cancelled=cancelled,
                        )
                    elif description['dataset'] in XIAOXIANG_ACTIVITY_DATASETS:
                        from xiaoxiang_activity import generate_activity_export
                        workbook = generate_activity_export(description['dataset'], directory,
                                                            log=progress_log, cancelled=cancelled)
                    else:
                        workbook = generate_detail(description['dataset'], description['start'], description['end'],
                                                   directory, log=progress_log, cancelled=cancelled,
                                                   all_dates=all_dates)
                    if description['dataset'] != RIDER_ARCHIVE_DATASET and (
                            all_dates or description['dataset'] in (
                                RIDER_ORDER_DETAIL_DATASET, XIAOXIANG_ATTENDANCE_DATASET,
                                XIAOXIANG_PENALTY_DATASET, XIAOXIANG_PENALTY_RAW_DATASET,
                                XIAOXIANG_RIDER_MONTHLY_DATASET,
                                *XIAOXIANG_ACTIVITY_DATASETS)):
                        # 通知附件与平台活动导出允许带“缺日期”标记，直接沿用生成文件名。
                        description['filename'] = workbook.name
                    return [publish(workbook, root, description)]
                run_step([description], rider_daily_download)
        finally:
            if needs_collection_lock:
                COLLECTION_LOCK.release()
        return files

    if selected == {OFFLINE_REFERRALS_DATASET}:
        from fengshen_invite_enrichment import (
            filter_offline_referrals,
            load_or_fetch_offline_referrals,
            write_offline_referrals_workbook,
        )
        all_offline = load_or_fetch_offline_referrals(root, cancelled=cancelled, log=progress_log)
        all_months = config.get('invitation_all_months') is not False
        target_months = None if all_months else set(config.get('months') or [config['start'][:7]])
        merged_offline_rows = []
        published_cities = 0
        for description in requested:
            def offline_download(description=description):
                nonlocal published_cities
                city = description['city']
                city_rows = filter_offline_referrals(all_offline, city=city, target_months=target_months)
                out_dir = root / '原始资料' / archive_component(city) / 'offline_referrals'
                out_path = write_offline_referrals_workbook(out_dir / 'result.xlsx', city_rows)
                merged_offline_rows.extend(city_rows)
                published = [publish(out_path, root, description)]
                published_cities += 1
                return published
            run_step([description], offline_download)
        if len(config.get('cities', ())) > 1 and published_cities > 1:
            from download_pipeline import reserve_local_work
            reserve_local_work()
            merged_offline_rows.sort(key=lambda r: (str(r[2] or '')[:10], str(r[3] or '')), reverse=True)
            summary_path = root / '原始资料' / '线下内推汇总.xlsx'
            write_offline_referrals_workbook(summary_path, merged_offline_rows)
            summary_item = {
                'city': '多城市汇总',
                'dataset': OFFLINE_REFERRALS_DATASET,
                'start': config['start'],
                'end': config['end'],
                'artifact_role': 'summary',
            }
            files.append(publish(summary_path, root, summary_item))
            checkpoint_manifest()
            progress_log(f"[汇总] 线下内推多城市汇总已生成：{len(merged_offline_rows)} 行")
        return files

    blue_sources = []
    if selected and selected<=MERCHANT_DATASETS:
        from fengshen_merchant_exports import source_directory as merchant_source_directory,source_key as merchant_source_key
        merchant_outputs=[]
        with managed_runner() as runner:
            for description in requested:
                def merchant_download(description=description):
                    city=description['city'];directory=merchant_source_directory(root,description['dataset'],city);context.update(raw=directory,kind=description['dataset'])
                    source=(config.get('resume_merchant_sources') or {}).get(merchant_source_key(city,description['dataset']))
                    scope={} if city==MERCHANT else {'city':city,'agency_id':mapping[city]}
                    if description['dataset']==INVITATIONS:
                        if config.get('invitation_all_months') is False:
                            scope={**scope,'all_months':False,'months':list(config.get('months') or [description['start'][:7]])}
                        if 'exclude_separation' in config or 'include_separation' in config:
                            scope={**scope,'include_separation':separation_filter.filter_direction(config)}
                    path=runner.merchant_source(description['dataset'],directory,description['start'],description['end'],source,**scope)
                    merchant_outputs.append((description,path))
                    return [publish(path,root,description)]
                run_step([description],merchant_download)
        invitation_sources=[(description,path) for description,path in merchant_outputs
                            if description['dataset']==INVITATIONS]
        if config.get('merchant_by_city') and len(config['cities'])>1 and len(invitation_sources)>1:
            from invitation_summary import merge_invitation_workbooks
            from download_pipeline import reserve_local_work
            reserve_local_work()
            progress_log(f"[汇总] 正在生成多城市邀请记录汇总：{len(invitation_sources)} 个城市")
            summary=root/'merchant_sources'/'invitation_summary.xlsx'
            summary.parent.mkdir(parents=True,exist_ok=True)
            proof=merge_invitation_workbooks([path for _,path in invitation_sources],summary,
                                             {'商家编号':'多个城市','站点范围':'全部可见站点',
                                              '日期范围':'不按日期筛选'})
            summary_item={**invitation_sources[0][0],'city':'多城市','dataset':'invitation_summary',
                          'artifact_role':'summary'}
            entry=publish(summary,root,summary_item)
            files.append(entry)
            checkpoint_manifest()
            progress_log(f"[汇总] 邀请记录汇总已生成：{proof['rows']} 行")
        return files
    directory_session_version = None
    if 'abnormal_riders' in selected:
        from platform_auth_control import version as auth_version
        directory_session_version = auth_version('lanorange_mdr')
    early_materials_pool = None
    early_materials_future = None
    early_binding_sources = None
    mdr_sources = []
    mdr_items = [description for description in requested if description['dataset'] in MDR_DATASETS]
    early_materials_cfg = config.get('resume_binding_materials', {})
    early_fresh_binding = any(
        value['dataset'] == 'payment_binding'
        and not early_materials_cfg.get(value['city'] + '|' + value['start'][:7])
        for value in requested
    )
    if early_fresh_binding and runner_factory is None:
        # 双槽位独立直连：直接核验闪购商翼槽位，不切换全局 active_slot_id，避免与小象任务互斥或串号。
        import baize_accounts
        snap = baize_accounts.snapshot_for_type('shanggou', force=False)
        if snap.get('state') != 'ready' or snap.get('account_type') != 'shanggou':
            raise BillCollectionError(snap.get('message') or '商翼（闪购）尚未登录或会话已失效，请在系统连接中登录后重试')
    if early_fresh_binding and runner_factory is None and (mdr_items or config.get('task_kind') == 'payroll_source'):
        from concurrent.futures import ThreadPoolExecutor
        import contextvars
        from binding_sources_http import BindingSources
        def _early_material_log(message, *args, **kwargs):
            progress_log('[资料] ' + str(message), *args, **kwargs)
        early_binding_sources = BindingSources(
            root / '原始资料' / '支付绑定公共来源', _early_material_log, cancelled,
            required_account_type='shanggou', ignore_run_id=config.get('_run_id'),
            use_shared_cache=True, force_refresh=bool(config.get('force_refresh_binding')))
        early_months = sorted({value['start'][:7] for value in requested
                               if value['dataset'] == 'payment_binding'})
        early_materials_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='binding-materials')
        def _early_prefetch_materials():
            with ThreadPoolExecutor(max_workers=2, thread_name_prefix='binding-source-prefetch') as pool:
                employees = pool.submit(contextvars.copy_context().run, early_binding_sources.employees)
                proxies = pool.submit(
                    contextvars.copy_context().run,
                    lambda: {month: early_binding_sources.proxies(month) for month in early_months},
                )
                return employees.result(), proxies.result()
        early_materials_future = early_materials_pool.submit(
            contextvars.copy_context().run, _early_prefetch_materials)
    if mdr_items:
        from concurrent.futures import ThreadPoolExecutor
        import contextvars
        from lanorange_mdr_download import collect as mdr_collect, platform_cities
        from download_concurrency import AdaptiveThrottle, DEFAULT_MAX_WORKERS, run_with_adaptive_retry

        # 一次性预拉取新蓝橙城市与项目映射，避免每城重复查询
        mdr_city_cache = {}
        mdr_rows_error = None
        selected_project_names = set(config.get('mdr_projects') or [])
        mdr_project_code_by_name = {}
        try:
            import lanorange_mdr_directory as _mdr_dir
            _dir_data = _mdr_dir.load(progress_log, cancelled)
            for _proj in _dir_data.get('projects') or []:
                if _proj.get('name') and _proj.get('code'):
                    mdr_project_code_by_name[_proj['name']] = _proj['code']
        except Exception:
            pass
        try:
            mdr_rows = platform_cities(progress_log, cancelled)
        except Exception as exc:
            mdr_rows = []
            mdr_rows_error = exc
        for description in mdr_items:
            city = description['city']
            if city in mdr_city_cache:
                continue
            if city in (ALL_CITIES, '全部城市'):
                proj_code = None
                if len(selected_project_names) == 1:
                    only_name = next(iter(selected_project_names))
                    proj_code = mdr_project_code_by_name.get(only_name)
                    if not proj_code:
                        for pname, pcode in mdr_project_code_by_name.items():
                            if only_name in pname or pname in only_name:
                                proj_code = pcode
                                break
                mdr_city_cache[city] = (None, proj_code)
                continue
            if mdr_rows_error is not None:
                mdr_city_cache[city] = mdr_rows_error
                continue
            matched = match_city(mdr_rows, city)
            if matched is None:
                mdr_city_cache[city] = BillCollectionError(f'新蓝橙未找到城市“{city}”，请确认平台授权范围')
                continue
            city_id, project_code = city_identity(matched)
            if city_id is None:
                mdr_city_cache[city] = BillCollectionError(f'新蓝橙城市“{city}”编号异常，未提交导出')
                continue
            if len(selected_project_names) == 1:
                only_name = next(iter(selected_project_names))
                project_code = mdr_project_code_by_name.get(only_name) or project_code
            mdr_city_cache[city] = (city_id, project_code)

        mdr_workers = min(DEFAULT_MAX_WORKERS, len(mdr_items))
        mdr_throttle = AdaptiveThrottle(mdr_workers)
        shared_mdr_session = None
        has_live_mdr = any(
            not config.get('resume_lanorange_sources', {}).get(source_key(d['city'], d['dataset']))
            for d in mdr_items
        )
        if len(mdr_items) > 1 and has_live_mdr and not hasattr(mdr_collect, 'assert_called'):
            try:
                from binding_sources_http import authenticated as _mdr_auth
                shared_mdr_session = _mdr_auth('lanorange_mdr', progress_log, cancelled)
            except Exception:
                shared_mdr_session = None

        def _collect_mdr_parallel(description):
            kind = description['dataset']
            city = description['city']
            resume = config.get('resume_lanorange_sources', {}).get(source_key(city, kind))
            directory = mdr_source_directory(root, city, kind)
            months = None
            if kind in MDR_PRICE_DATASETS or kind in MDR_MONTH_DATASETS:
                months = config.get('lanorange_months') or config.get('months') or None
            buffered_logs = []
            def item_log(message, *args, **kwargs):
                buffered_logs.append((message, args, kwargs))
            try:
                resolved = mdr_city_cache.get(city)
                if isinstance(resolved, BaseException):
                    raise resolved
                city_id, project_code = resolved

                def _invoke_mdr():
                    if shared_mdr_session is not None and not resume:
                        try:
                            return mdr_collect(
                                kind, directory, item_log, cancelled, resume,
                                city=city, city_id=city_id, project_code=project_code, months=months,
                                session=shared_mdr_session,
                            )
                        except SourceAuthenticationRequired:
                            pass
                    return mdr_collect(
                        kind, directory, item_log, cancelled, resume,
                        city=city, city_id=city_id, project_code=project_code, months=months,
                    )

                source = run_with_adaptive_retry(
                    _invoke_mdr,
                    throttle=mdr_throttle,
                    cancelled=cancelled,
                    log=item_log,
                    label=f'新蓝橙/{city}/{kind}',
                )
                return {'source': source, 'logs': buffered_logs}
            except BaseException as exc:
                return {'error': exc, 'logs': buffered_logs}

        try:
            with ThreadPoolExecutor(max_workers=mdr_workers, thread_name_prefix='lanorange-mdr') as mdr_pool:
                mdr_futures = {
                    id(desc): mdr_pool.submit(contextvars.copy_context().run, _collect_mdr_parallel, desc)
                    for desc in mdr_items
                }
                for description in mdr_items:
                    def mdr_publish(description=description):
                        kind = description['dataset']
                        city = description['city']
                        directory = mdr_source_directory(root, city, kind)
                        context.update(raw=directory, kind=kind)
                        outcome = mdr_futures[id(description)].result()
                        for message, args, kwargs in outcome.get('logs', ()):
                            progress_log(message, *args, **kwargs)
                        if 'error' in outcome:
                            raise outcome['error']
                        description['delivery_kind'] = 'platform_original'
                        source = outcome['source']
                        if source is None:
                            label = MDR_DATASETS[kind]['label']
                            return [{
                                **description,
                                'empty_no_file': True,
                                'warning': f'新蓝橙{label}（{city}）查询结果为 0 条，平台未生成导出文件',
                            }]
                        mdr_sources.append((description, source))
                        return [publish(source, root, description)]
                    run_step([description], mdr_publish)
        finally:
            if shared_mdr_session is not None:
                try:
                    shared_mdr_session.close()
                except Exception:
                    pass
    # 异常骑手整理（生成表）只依赖蓝橙成品，在进入风神采集前生成，
    # 纯蓝橙任务因此无需风神登录。
    for description in requested:
        if description['dataset'] != 'abnormal_riders':
            continue
        def abnormal_riders_generate(description=description):
            def find(dataset, optional=False):
                fallback = None
                for entry in files:
                    if entry.get('dataset') != dataset:
                        continue
                    candidate = (root / entry['relative_path']).resolve()
                    if not candidate.is_file():
                        continue
                    if entry.get('city') == ALL_CITIES:
                        return candidate
                    fallback = fallback or candidate
                if fallback is not None:
                    return fallback
                if optional:
                    return None
                raise BillCollectionError(
                    f"异常骑手整理缺少来源资料：{DATASETS.get(dataset, dataset)}")
            from abnormal_riders import generate_abnormal_riders
            if blue_only:
                # All platform requests and source publication have finished.
                # This tail never opens a browser or performs another export.
                from download_pipeline import release_collection_for_local_work
                release_collection_for_local_work()
            generated_dir = source_directory(root, ALL_CITIES, 'abnormal_riders')
            generated_dir.mkdir(parents=True, exist_ok=True)
            context.update(raw=generated_dir, kind='abnormal_riders')
            set_phase("generating")
            from station_city_resolution import read_directory
            try:
                station_directory = read_directory(expected_version=directory_session_version)
            except Exception:
                station_directory = {}
                progress_log('站点目录暂未获取：保留人工映射和来源资料中的城市，无法确认的归属标为待核对')
            generated = generate_abnormal_riders(
                find("lcmdr_batch_exit"),
                find("lcmdr_exit"),
                find("lcmdr_exit_report"),
                find("lcmdr_leave"),
                find("lcmdr_archive"),
                generated_dir,
                log=progress_log, cancelled=cancelled,
                detail_file=find("rider_detail", optional=True),
                info_file=find("rider_info", optional=True), station_directory=station_directory)
            return [publish(generated, root, description)]
        run_step([description], abnormal_riders_generate)
    def _build_multi_city_summaries():
        # 全平台多城市下载完成后，按资料类型各自生成一份独立汇总表（保留所有单城文件）。
        # 业务报表生成任务（task_kind == 'generate'）有专属的多城市汇总流程，无需对中间源资料额外汇总。
        if cancelled.is_set() or not files or config.get('task_kind') == 'generate':
            return
        from multi_city_summary import build_dataset_city_summary, collect_summary_groups
        from download_archive import LABELS as ARCHIVE_LABELS
        summary_groups = collect_summary_groups(root, files)
        if not summary_groups:
            return
        set_phase("publishing")
        role_suffix_map = {
            'problem_summary': '汇总',
            'problem_detail': '明细',
        }
        for (dataset_key, role_key), group_entries in summary_groups.items():
            if cancelled.is_set():
                break
            first_entry = group_entries[0][2]
            base_label = ARCHIVE_LABELS.get(dataset_key, DATASETS.get(dataset_key, dataset_key))
            role_label = role_suffix_map.get(role_key, role_key if role_key else '')
            display_label = f'{base_label}{role_label}' if role_label and role_label not in base_label else base_label
            try:
                base_name = archive_filename(
                    '多城市汇总', dataset_key, first_entry.get('start', config['start']),
                    first_entry.get('end', config['end']), suffix='.xlsx',
                    stamp=config.get('archive_created_at'),
                    months=platform_months(config, dataset_key),
                )
            except Exception:
                base_name = f"多城市汇总_{archive_component(display_label)}.xlsx"
            if role_label and role_label not in base_name:
                stem = Path(base_name).stem
                base_name = f'{stem}_{role_label}.xlsx'
            tmp_dir = root / '原始资料' / '多城市汇总临时'
            tmp_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = tmp_dir / f'.summary_{uuid.uuid4().hex}.xlsx'
            try:
                _, merged_rows = build_dataset_city_summary(
                    tmp_path,
                    display_label,
                    [(c_name, c_path) for c_name, c_path, _ in group_entries],
                    cancelled=cancelled,
                )
                summary_desc = {
                    **first_entry,
                    'city': '多城市汇总',
                    'dataset': dataset_key,
                    'artifact_role': 'summary',
                    'filename': base_name,
                    'skip_excel_format': True,
                }
                summary_entry = publish(tmp_path, root, summary_desc)
                files.append(summary_entry)
                checkpoint_manifest()
                progress_log(
                    f"[汇总] {display_label}：{len(group_entries)} 个城市已合并生成独立汇总表"
                    f"（{merged_rows} 行）→ {summary_entry['name']}"
                )
            except Exception as exc:
                progress_log(f"[汇总] {display_label} 多城市汇总跳过（已保留各城市原表）：{exc}")
            finally:
                tmp_path.unlink(missing_ok=True)

    if all(value['dataset'] in MDR_DATASETS
           or value['dataset'] == 'abnormal_riders'
           for value in requested):
        _build_multi_city_summaries()
        return files
    with managed_runner() as runner:
        binding_sources = early_binding_sources
        binding_jobs = []
        followup_jobs = []
        deferred_followup_bindings = {}
        binding_tables = {}
        binding_pool = None
        binding_cancel_path = None
        order_jobs = []
        order_pool = None
        order_city_count = len({value['city'] for value in requested if value['dataset'] in ('fraud', 'problem')})
        if order_city_count > 1 and getattr(runner, 'generation_processes', False) is True:
            from concurrent.futures import ThreadPoolExecutor
            order_pool = ThreadPoolExecutor(max_workers=min(3, order_city_count), thread_name_prefix='order-city-finalize')
        materials_pool = early_materials_pool
        materials_future = early_materials_future
        binding_count = sum(1 for value in requested if value['dataset'] == 'payment_binding')
        if binding_count > 1 and getattr(runner, 'generation_processes', False) is True:
            import multiprocessing
            import tempfile
            from concurrent.futures import ProcessPoolExecutor
            # 生成是 CPU 密集且 GIL 限制线程扩展；每城独立进程并行，
            # 采集仍串行共用风神会话。
            try:
                workers = max(1, int(config.get('binding_workers',
                                                os.environ.get('PAYROLL_BINDING_WORKERS', '6'))))
            except (TypeError, ValueError):
                workers = 6
            cancel_fd, binding_cancel_path = tempfile.mkstemp(prefix='binding-cancel-', suffix='.flag')
            os.close(cancel_fd)
            os.unlink(binding_cancel_path)
            binding_pool = ProcessPoolExecutor(
                max_workers=min(workers, binding_count),
                mp_context=multiprocessing.get_context('spawn'))
            binding_workers = min(workers, binding_count)
        else:
            binding_workers = 0
        materials = config.get('resume_binding_materials', {})
        fresh_binding = any(value['dataset'] == 'payment_binding'
                            and not materials.get(value['city'] + '|' + value['start'][:7])
                            for value in requested)
        if fresh_binding and config.get('task_kind') != 'payroll_source' and materials_future is None:
            from concurrent.futures import ThreadPoolExecutor
            from binding_sources_http import BindingSources
            def material_log(message, *args, **kwargs):
                # 后台资料日志不得改变当前城市/子项的采集阶段。
                progress_log('[资料] ' + str(message), *args, **kwargs)
            binding_sources = BindingSources(
                root / '原始资料' / '支付绑定公共来源', material_log, cancelled,
                required_account_type='shanggou', ignore_run_id=config.get('_run_id'),
                use_shared_cache=True, force_refresh=bool(config.get('force_refresh_binding')))
            months = sorted({value['start'][:7] for value in requested if value['dataset'] == 'payment_binding'})
            materials_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='binding-materials')
            def prefetch_materials():
                import contextvars
                # 商翼与新蓝橙互不依赖，并行拉取；统一缓存一次供所有城市复用。
                with ThreadPoolExecutor(max_workers=2, thread_name_prefix='binding-source-prefetch') as pool:
                    employees = pool.submit(contextvars.copy_context().run, binding_sources.employees)
                    proxies = pool.submit(contextvars.copy_context().run, lambda: {month: binding_sources.proxies(month) for month in months})
                    return employees.result(), proxies.result()
            import contextvars
            materials_future = materials_pool.submit(contextvars.copy_context().run, prefetch_materials)
        source_pool = None
        source_lanes = []
        if (fresh_binding and binding_count > 1
                and config.get('source_lanes') == 2
                and getattr(runner, 'parallel_sources', False) is True):
            # 风神“切换城市”是账号级共享状态，跨城市并行会让另一路身份漂移；
            # 因此只并行同城的不同资料，城市之间保持串行。
            source_lanes = runner.lanes(3)[1:]
            if len(source_lanes) > 1:
                from concurrent.futures import ThreadPoolExecutor
                from queue import Queue
                source_pool = ThreadPoolExecutor(max_workers=len(source_lanes),
                                                 thread_name_prefix='binding-source')
                source_slots = Queue()
                for index in range(len(source_lanes)):
                    source_slots.put(index)
                progress_log(f"[调度] 支付绑定源资料：同一城市内 {len(source_lanes)} 路并行导出，"
                             "城市之间仍按顺序采集")
        try:
            batch_details = {}
            batch_accounts = {}
            batch_infos = {}
            failed_batch_keys = set()
            if (config.get('batch_detail', True) and fresh_binding and binding_count > 1
                    and not (set(config['datasets']) & {'rider_detail', 'receive_account', 'rider_info'})
                    and getattr(runner, 'batch_sources', False) is True):
                fresh = [value for value in requested if value['dataset'] == 'payment_binding'
                         and not materials.get(value['city'] + '|' + value['start'][:7])]
                if fresh:
                    groups = {}
                    for value in fresh:
                        groups.setdefault(value['start'][:7], []).append(value)
                    batch_failed_cities = {}
                    try:
                        skip_batch_detail = ('abnormal_followup' in selected and 'rider_detail' not in selected)
                        for month, values in sorted(groups.items()):
                            plans = [SimpleNamespace(city=value['city'], agency_id=mapping[value['city']],
                                                     start=value['start'], end=value['end'],
                                                     month=month) for value in values]
                            batch_details.update(runner.batch_detail(
                                plans, root, batch_accounts, batch_infos,
                                failed_cities=batch_failed_cities,
                                skip_detail=skip_batch_detail))
                    except Exception as exc:
                        message = str(_failure(exc, 'collect', 'rider_detail'))
                        log(message)
                        failed_batch_keys = {(value['city'], value['start'][:7]) for value in fresh}
                        dependent_followups = [
                            value for value in requested
                            if value['dataset'] == 'abnormal_followup'
                            and (value['city'], value['start'][:7]) in failed_batch_keys
                        ]
                        update(fresh + dependent_followups, 'error', message, phase='failed', **failure_context(exc))
                        checkpoint_manifest()
                        if set(config['datasets']) <= {'payment_binding', 'abnormal_followup'}:
                            return files
                    if batch_failed_cities:
                        for (failed_city, failed_month), failed_exc in batch_failed_cities.items():
                            failed_key = (failed_city, failed_month)
                            failed_batch_keys.add(failed_key)
                            message = str(_failure(failed_exc, 'collect', 'rider_detail'))
                            city_fresh = [
                                value for value in fresh
                                if (value['city'], value['start'][:7]) == failed_key
                            ]
                            city_followups = [
                                value for value in requested
                                if value['dataset'] == 'abnormal_followup'
                                and (value['city'], value['start'][:7]) == failed_key
                            ]
                            if city_fresh or city_followups:
                                update(city_fresh + city_followups, 'error', message, phase='failed',
                                       **failure_context(failed_exc))
                        checkpoint_manifest()
                        all_fresh_keys = {(value['city'], value['start'][:7]) for value in fresh}
                        if (all_fresh_keys <= failed_batch_keys
                                and set(config['datasets']) <= {'payment_binding', 'abnormal_followup'}):
                            return files
            def local_binding(source_paths, employees, proxies, plan, directory, logger, event, cache, exchange,
                              full_binding_dir=None, write_full_binding=False, refresh_binding_only=False):
                from binding_download import generate_binding
                with generation_context(cache, exchange):
                    return generate_binding(source_paths, employees, proxies, plan, directory, logger, event,
                                            full_binding_dir=full_binding_dir,
                                            write_full_binding=write_full_binding,
                                            refresh_binding_only=refresh_binding_only)

            def _publish_binding_info(job, file, stats):
                info = publish(file, job['output'], job['description'])
                return [info]

            def finalize_binding_jobs(city=None, month=None, ready_only=False):
                jobs = [job for job in binding_jobs if city is None or (job['description']['city'] == city and job['description']['start'][:7] == month)]
                if ready_only:
                    jobs = [job for job in jobs if job.get('future') is None or job['future'].done()]
                binding_jobs[:] = [job for job in binding_jobs if job not in jobs]
                for job in jobs:
                    def finalize(job=job):
                        context.update(raw=job['directory'], kind='payment_binding')
                        # 先等待后台生成结束（此后日志不再追加），再按序回放缓冲日志。
                        set_phase('generating')
                        if cancelled.is_set() and binding_cancel_path:
                            Path(binding_cancel_path).touch(exist_ok=True)
                        result = job['generate']()
                        if job.get('process'):
                            file, stats, generated_logs, filter_seconds = result
                            for message, args, kwargs in generated_logs:
                                progress_log(message, *args, **kwargs)
                            if filter_seconds:
                                from generation_performance import record
                                record('source_row_filter', filter_seconds)
                        else:
                            file, stats = result
                            if job['logs'] is not None:
                                for message, args, kwargs in job['logs']:
                                    progress_log(message, *args, **kwargs)
                                job['logs'].clear()
                        return _publish_binding_info(job, file, stats)
                    run_step([job['description']], finalize)

            def finalize_followup_jobs(ready_only=False):
                jobs = [job for job in followup_jobs if not ready_only or job['future'].done()]
                followup_jobs[:] = [job for job in followup_jobs if job not in jobs]
                for job in jobs:
                    if cancelled.is_set() and binding_cancel_path:
                        Path(binding_cancel_path).touch(exist_ok=True)
                    payload = job['future'].result()
                    binding_part = payload.get('binding') or {}
                    followup_part = payload.get('followup') or {}

                    def finalize_b(job=job, binding_part=binding_part):
                        context.update(raw=job['directory'], kind='payment_binding')
                        set_phase('generating')
                        for message, args, kwargs in binding_part.get('logs', ()):
                            progress_log(message, *args, **kwargs)
                        if binding_part.get('error'):
                            raise BillCollectionError(binding_part['error'])
                        filter_seconds = binding_part.get('filter_seconds', 0.0)
                        if filter_seconds:
                            from generation_performance import record
                            record('source_row_filter', filter_seconds)
                        return _publish_binding_info(job, Path(binding_part['file']), binding_part.get('stats'))
                    run_step([job['description']], finalize_b)

                    def finalize_f(job=job, binding_part=binding_part, followup_part=followup_part):
                        context.update(raw=job['followup_dir'], kind='abnormal_followup')
                        set_phase('generating')
                        if binding_part.get('error'):
                            raise BillCollectionError(
                                f"异常骑手跟进缺少来源资料：{DATASETS.get('payment_binding', 'payment_binding')}")
                        for message, args, kwargs in followup_part.get('logs', ()):
                            progress_log(message, *args, **kwargs)
                        if followup_part.get('error'):
                            raise BillCollectionError(followup_part['error'])
                        return [publish(Path(followup_part['file']), job['output'], job['followup_description'])]
                    run_step([job['followup_description']], finalize_f)

            def finalize_order_jobs(*, ready_only=False, max_pending=None):
                while order_jobs:
                    if ready_only and not order_jobs[0]['future'].done():
                        break
                    if max_pending is not None and len(order_jobs) <= max_pending and not order_jobs[0]['future'].done():
                        break
                    job = order_jobs.pop(0)
                    def finalize(job=job):
                        context.update(raw=job['raw'] / 'issue_orders', kind='issue_orders', resuming=False)
                        set_phase('validating')
                        result, worker_timings = job['future'].result()
                        from generation_performance import record
                        for metric_name, seconds in worker_timings.items():
                            record('orders:' + metric_name, seconds)
                        proof = result.get('问题单', {}).get('separation_filter')
                        if proof:
                            summary = proof['summary']
                            progress_log(
                                f"[过滤] {job['city']} problem 取分离站点过滤"
                                f"（{'仅保留' if job['separation_include'] else '排除'}）："
                                f"{summary['rows_before']} → {summary['rows_after']} 行")
                        staged = []
                        for kind in job['order_selected']:
                            if kind == 'problem':
                                paths = problem_paths(job['generated'], job['city'])
                                is_payroll_internal = bool(config.get('_payroll_child_internal'))
                                if (not is_payroll_internal) or bool(config.get('_payroll_include_problem_detail')):
                                    for role, key in (('problem_detail', 'detail'),
                                                      ('problem_summary', 'summary')):
                                        staged.append(publish(
                                            paths[key], job['output'],
                                            {**item(job['city'], kind), 'artifact_role': role, 'pre_formatted': True,
                                             **({'record_hidden': True} if is_payroll_internal else {}),
                                             **({'skip_excel_format': True} if role == 'problem_detail' else {}),
                                             'filename': _problem_deliverable_filename(job['city'], job['plan'].start, job['plan'].end, role)}))
                                staged.append(publish(
                                    paths['csv'], job['output'],
                                    {**item(job['city'], kind), 'record_hidden': True, 'pre_formatted': True}))
                            else:
                                source = job['generated'] / (job['city'] + '-' + DATASETS[kind] + '_auto.csv')
                                staged.append(publish(source, job['output'], item(job['city'], kind)))
                        _log_order_business_summary(job['city'], job['plan'], result, job.get('pipeline'), staged, progress_log)
                        return staged
                    run_step(job['items'], finalize)
            for city in config["cities"]:
                _checkpoint(cancelled)
                city_selected = {value["dataset"] for value in requested if value["city"] == city}
                city_selected.difference_update(MDR_DATASETS)
                if not city_selected:
                    continue
                plan = SimpleNamespace(city=city, agency_id=mapping[city], start=config["start"], end=config["end"])
                city_name = archive_component(city)
                raw, output = root / "原始资料" / city_name, root
                raw.mkdir(parents=True, exist_ok=True)
                output.mkdir(exist_ok=True)
                for kind in sorted(city_selected & MERCHANT_DATASETS):
                    description = item(city, kind)
                    def city_bill(kind=kind, description=description):
                        from fengshen_merchant_exports import source_directory, source_key
                        directory = source_directory(root, kind, city)
                        context.update(raw=directory, kind=kind)
                        source = config.get('resume_merchant_sources', {}).get(source_key(city, kind))
                        scope = {'city': city, 'agency_id': mapping[city]}
                        if kind == INVITATIONS:
                            if config.get('invitation_all_months') is False:
                                scope.update(all_months=False, months=list(config.get('months') or [description['start'][:7]]))
                            if 'exclude_separation' in config or 'include_separation' in config:
                                scope['include_separation'] = separation_filter.filter_direction(config)
                        path = runner.merchant_source(kind, directory, description['start'], description['end'], source, **scope)
                        return [publish(path, root, description)]
                    run_step([description], city_bill)
                if 'payment_binding' in city_selected:
                    finalize_followup_jobs(ready_only=True)
                    from binding_download import month_periods, generate_binding
                    from binding_sources_http import BindingSources
                    if binding_sources is None:
                        binding_sources = BindingSources(
                            root / '原始资料' / '支付绑定公共来源', progress_log, cancelled,
                            required_account_type='shanggou', ignore_run_id=config.get('_run_id'))
                    for month, first, last in month_periods(config['start'], config['end']):
                        if (city, month) in failed_batch_keys:
                            continue
                        description = item(city, 'payment_binding', first, last)
                        if _item_key(description) not in requested_keys:
                            continue
                        followup_item_present = (
                            'abnormal_followup' in city_selected
                            and _item_key(item(city, 'abnormal_followup', first, last)) in requested_keys
                        )
                        def prepare():
                            directory = raw / 'payment_binding' / month
                            directory.mkdir(parents=True, exist_ok=True)
                            context.update(raw=directory, kind='payment_binding')
                            binding_plan = SimpleNamespace(city=city, agency_id=plan.agency_id,
                                                           start=first, end=last, month=month,
                                                           allow_rider_detail_cache=True)
                            # Authenticate external dependencies before submitting Fengshen exports.
                            materials = config.get('resume_binding_materials', {}).get(city + '|' + month)
                            if materials:
                                from binding_recovery import copy_materials
                                source_paths = copy_materials(materials, directory / 'recovered')
                                employees, proxies = source_paths.pop('employees'), source_paths.pop('proxies')
                                atomic_json(directory / 'recovery_proof.json', {'original_run': config.get('retry_of'),
                                            'materials': materials, 'exports_submitted': False})
                                progress_log('[恢复] 五类原始资料完整性校验通过，仅恢复生成，不重新导出')
                            else:
                                source_paths = {}
                                employees = proxies = None
                            kinds = ('rider_info', 'rider_detail', 'receive_account') if config.get('task_kind') == 'payroll_source' else ('rider_detail', 'receive_account', 'rider_info')
                            if not materials:
                                plans = {}
                                for kind in kinds:
                                    if kind == 'receive_account':
                                        calendar = MonthlyBillRequest(month)
                                        plans[kind] = SimpleNamespace(city=city, agency_id=plan.agency_id, month=month,
                                                                      start=calendar.start, end=calendar.end)
                                    else:
                                        plans[kind] = binding_plan
                                def _collect_delivery_fee_detail(lane_runner, target_plan, target_dir):
                                    from delivery_fee_detail import aggregate_delivery_fee_to_rider_detail
                                    daily_dir = target_dir / 'agency_daily'
                                    daily_manifest = lane_runner.daily(target_plan, daily_dir, {'delivery_fee'})
                                    daily_archive = _download_file(daily_manifest, daily_dir, 'agency_daily', target_plan)
                                    unpacked_daily = unpack_daily(
                                        daily_archive, target_dir / 'daily_unpacked',
                                        expected_kinds={DATASETS['delivery_fee']},
                                    )
                                    delivery_csv = unpacked_daily[DATASETS['delivery_fee']]
                                    validate_daily(delivery_csv, target_plan)
                                    aggregated_csv = target_dir / f'骑手数据明细_{target_plan.start}_{target_plan.end}.csv'
                                    stats = aggregate_delivery_fee_to_rider_detail(
                                        delivery_csv, aggregated_csv, target_plan.start, target_plan.end
                                    )
                                    progress_log(
                                        f"[配送费聚合] {target_plan.city} · {target_plan.start}~{target_plan.end}："
                                        f"扫描 {stats['total_delivery_rows']} 条，保留完成单 {stats['completed_order_rows']} 条"
                                        f"（剔除非完成单 {stats['excluded_non_completed_rows']} 条），"
                                        f"聚合骑手日明细 {stats['aggregated_rows']} 行 / {stats['riders']} 人"
                                    )
                                    return aggregated_csv

                                if source_pool is not None and len(kinds) > 1:
                                    def fetch(kind):
                                        index = source_slots.get()
                                        lane = source_lanes[index]
                                        try:
                                            with lane.capture() as messages:
                                                try:
                                                    source_raw = directory / kind
                                                    if kind == 'rider_detail' and followup_item_present:
                                                        path = _collect_delivery_fee_detail(lane, plans[kind], source_raw)
                                                        return {'path': path, 'logs': list(messages)}
                                                    if kind == 'receive_account' and (city, month) in batch_accounts:
                                                        return {'path': batch_accounts[(city, month)],
                                                                'logs': list(messages)}
                                                    if kind == 'rider_info' and (city, month) in batch_infos:
                                                        return {'path': batch_infos[(city, month)],
                                                                'logs': list(messages)}
                                                    info = lane.rider_source(plans[kind], source_raw, kind)
                                                    path = _rider_source_file(info, source_raw, kind, plans[kind])
                                                    return {'path': path, 'logs': list(messages)}
                                                except Exception as exc:
                                                    return {'error': exc, 'logs': list(messages)}
                                        finally:
                                            source_slots.put(index)
                                    futures = {}
                                    for kind in kinds:
                                        _checkpoint(cancelled)
                                        futures[kind] = source_pool.submit(fetch, kind)
                                    results = {kind: futures[kind].result() for kind in kinds}
                                    errors = []
                                    for kind in kinds:
                                        result = results[kind]
                                        for message, args, kwargs in result.get('logs', ()):
                                            progress_log(message, *args, **kwargs)
                                        if 'error' in result:
                                            errors.append(result['error'])
                                        else:
                                            source_paths[kind] = result['path']
                                    if errors:
                                        raise errors[0]
                                elif (config.get('task_kind') == 'payroll_source'
                                      and runner_factory is None
                                      and getattr(runner, 'parallel_sources', False) is True):
                                    from concurrent.futures import ThreadPoolExecutor
                                    import contextvars
                                    # 先单路完成骑手信息导出以确认登录与短信导出验证，随后并行采集其余两项风神资料与外部平台资料。
                                    first_kind = kinds[0]
                                    _checkpoint(cancelled)
                                    first_raw = directory / first_kind
                                    first_info = runner.rider_source(plans[first_kind], first_raw, first_kind)
                                    source_paths[first_kind] = _rider_source_file(
                                        first_info, first_raw, first_kind, plans[first_kind])
                                    rest_kinds = kinds[1:]
                                    extra_lanes = runner.lanes(1 + len(rest_kinds))[1:]
                                    bg_sources = None
                                    if materials_future is None:
                                        def _bg_material_log(message, *args, **kwargs):
                                            progress_log('[资料] ' + str(message), *args, **kwargs)
                                        bg_sources = BindingSources(
                                            root / '原始资料' / '支付绑定公共来源', _bg_material_log, cancelled,
                                            required_account_type='shanggou', ignore_run_id=config.get('_run_id'),
                                            use_shared_cache=True, force_refresh=bool(config.get('force_refresh_binding')))
                                    def _fetch_rider_lane(lane, kind):
                                        with lane.capture() as messages:
                                            try:
                                                source_raw = directory / kind
                                                info = lane.rider_source(plans[kind], source_raw, kind)
                                                path = _rider_source_file(info, source_raw, kind, plans[kind])
                                                return {'path': path, 'logs': list(messages)}
                                            except Exception as exc:
                                                return {'error': exc, 'logs': list(messages)}
                                    with ThreadPoolExecutor(max_workers=len(rest_kinds) + (2 if bg_sources is not None else 0),
                                                            thread_name_prefix='payroll-binding') as p_pool:
                                        rider_futs = {
                                            kind: p_pool.submit(
                                                contextvars.copy_context().run,
                                                _fetch_rider_lane, extra_lanes[idx], kind)
                                            for idx, kind in enumerate(rest_kinds)
                                        }
                                        emp_fut = p_pool.submit(contextvars.copy_context().run, bg_sources.employees) if bg_sources is not None else None
                                        prx_fut = p_pool.submit(contextvars.copy_context().run, bg_sources.proxies, month) if bg_sources is not None else None
                                        rider_errors = []
                                        for kind in rest_kinds:
                                            res = rider_futs[kind].result()
                                            for message, args, kwargs in res.get('logs', ()):
                                                progress_log(message, *args, **kwargs)
                                            if 'error' in res:
                                                rider_errors.append(res['error'])
                                            else:
                                                source_paths[kind] = res['path']
                                        if rider_errors:
                                            raise rider_errors[0]
                                        if materials_future is not None:
                                            employees, proxies_by_month = materials_future.result()
                                            proxies = proxies_by_month[month]
                                        else:
                                            employees = emp_fut.result()
                                            proxies = prx_fut.result()
                                else:
                                    for kind in kinds:
                                        _checkpoint(cancelled)
                                        if kind == 'rider_detail' and followup_item_present:
                                            source_paths[kind] = _collect_delivery_fee_detail(
                                                runner, plans[kind], directory / kind
                                            )
                                            continue
                                        if kind == 'rider_detail' and (city, month) in batch_details:
                                            source_paths[kind] = batch_details[(city, month)]
                                            progress_log(f"[批量] {city} · {month} 骑手数据明细：使用全城市批量拆分结果")
                                            continue
                                        if kind == 'receive_account' and (city, month) in batch_accounts:
                                            source_paths[kind] = batch_accounts[(city, month)]
                                            progress_log(f"[批量] {city} · {month} 收薪账户：使用全城市分页查询结果")
                                            continue
                                        if kind == 'rider_info' and (city, month) in batch_infos:
                                            source_paths[kind] = batch_infos[(city, month)]
                                            progress_log(f"[批量] {city} · {month} 骑手信息：使用全城市批量拆分结果")
                                            continue
                                        source_raw = directory / kind
                                        if kind == 'receive_account':
                                            started = time.perf_counter()
                                            with stage('receive_account_export'):
                                                info = runner.rider_source(plans[kind], source_raw, kind)
                                            elapsed = time.perf_counter() - started
                                            if elapsed >= 8:
                                                progress_log(f"[慢] {city} · {month} 收薪账户导出 {elapsed:.1f} 秒（平台响应）")
                                        else:
                                            info = runner.rider_source(plans[kind], source_raw, kind)
                                        source_paths[kind] = _rider_source_file(info, source_raw, kind, plans[kind])
                            _checkpoint(cancelled)
                            if not materials and config.get('task_kind') != 'payroll_source':
                                if materials_future is not None:
                                    employees, proxies_by_month = materials_future.result()
                                    proxies = proxies_by_month[month]
                                else:
                                    employees = binding_sources.employees()
                                    proxies = binding_sources.proxies(month)
                            if not materials and config.get('task_kind') == 'payroll_source' and employees is None:
                                if materials_future is not None:
                                    employees, proxies_by_month = materials_future.result()
                                    proxies = proxies_by_month[month]
                                else:
                                    employees = binding_sources.employees()
                                    proxies = binding_sources.proxies(month)
                            full_binding_dir = root / '原始资料' / '支付绑定平台表'
                            first_city = next(
                                (value['city'] for value in requested
                                 if value['dataset'] == 'payment_binding'
                                 and (value['city'], value['start'][:7]) not in failed_batch_keys),
                                config['cities'][0] if config['cities'] else city,
                            )
                            first_month = min(
                                (value['start'][:7] for value in requested
                                 if value['dataset'] == 'payment_binding'
                                 and (value['city'], value['start'][:7]) not in failed_batch_keys),
                                default=month,
                            )
                            refresh_binding_only = bool(config.get('refresh_binding_only'))
                            write_full_binding = (not refresh_binding_only) and city == first_city and month == first_month
                            set_phase('validating')
                            # 与账单使用同一范围；全量模式不预先丢弃取分离骑手。
                            include = separation_filter.filter_direction(config)
                            if binding_pool is None:
                                exchange = TableExchange(shared_cache()) if followup_item_present else None
                                binding_tables[(city, month)] = exchange
                                for kind in source_paths:
                                    if kind in separation_filter.COLUMNS and include is not None:
                                        filtered, proof = separation_filter.filter_table(
                                            source_paths[kind], kind, include, directory, skip_unchanged=True)
                                        source_paths[kind] = filtered
                                        progress_log(f"{city} · {month} {DATASETS.get(kind, kind)}：取分离过滤"
                                                     f"（{'仅保留' if include else '排除'}）"
                                                     f"{proof['rows_before']} → {proof['rows_after']} 行")
                                generate = partial(local_binding, source_paths, employees, proxies, binding_plan,
                                                   directory, progress_log, cancelled, shared_cache(), exchange,
                                                   full_binding_dir, write_full_binding, refresh_binding_only)
                                binding_jobs.append({'description': description, 'output': output, 'directory': directory,
                                                     'generate': generate, 'logs': None,
                                                     'future': None, 'process': False})
                            else:
                                spec = {
                                    'paths': {kind: str(value) for kind, value in source_paths.items()},
                                    'labels': {kind: DATASETS.get(kind, kind) for kind in source_paths},
                                    'separation_include': include,
                                    'employees': str(employees), 'proxies': str(proxies),
                                    'plan': {'city': binding_plan.city, 'agency_id': binding_plan.agency_id,
                                             'start': binding_plan.start, 'end': binding_plan.end,
                                             'month': binding_plan.month},
                                    'directory': str(directory),
                                    'full_binding_dir': str(full_binding_dir),
                                    'write_full_binding': write_full_binding,
                                    'task_cache_key': str(root),
                                    'cancel_file': binding_cancel_path,
                                }
                                if followup_item_present:
                                    deferred_followup_bindings[(city, month)] = {
                                        'description': description,
                                        'output': output,
                                        'directory': directory,
                                        'spec': spec,
                                    }
                                else:
                                    from binding_generation_worker import generate_binding_process
                                    future = binding_pool.submit(generate_binding_process, spec)
                                    def generate(future=future):
                                        result = future.result()
                                        if result.get('error'):
                                            raise BillCollectionError(result['error'])
                                        return (Path(result['file']), result['stats'], result['logs'],
                                                result.get('filter_seconds', 0.0))
                                    binding_jobs.append({'description': description, 'output': output, 'directory': directory,
                                                         'generate': generate, 'logs': None,
                                                         'future': future, 'process': True})
                        run_prepare([description], prepare)
                        # 生成任务全部提交后再统一发布；此前逐城发布会在父进程串行阻塞提交。
                daily_selected = [key for key in ("delivery_fee", "penalty") if key in city_selected]
                if daily_selected:
                    def daily():
                        directory = raw / "agency_daily"
                        source_dir = resume_daily_sources.get(city)
                        context.update(raw=directory, kind="agency_daily", resuming=source_dir is not None)
                        if source_dir is not None:
                            source_dir = Path(source_dir).resolve()
                            if source_dir.is_relative_to(root) or not source_dir.is_dir():
                                raise BillCollectionError("原日账单恢复目录无效")
                            progress_log("[恢复] 仅查询原日账单任务并下载，不重新提交导出")
                            manifest = runner.resume_daily(plan, directory, set(daily_selected), source_dir)
                        else:
                            manifest = runner.daily(plan, directory, set(daily_selected))
                        set_phase("validating")
                        source = _download_file(manifest, directory, "agency_daily", plan)
                        unpacked = unpack_daily(source, raw / "daily_unpacked", expected_kinds={DATASETS[k] for k in daily_selected})
                        staged = []
                        for kind in daily_selected:
                            validate_daily(unpacked[DATASETS[kind]], plan)
                        for kind in daily_selected:
                            source = unpacked[DATASETS[kind]]
                            staged.append(publish(source, output, item(city, kind)))
                        return staged
                    run_step([item(city, key) for key in daily_selected], daily)
                if "rider_monthly" in city_selected:
                    for month in config["months"]:
                        request = MonthlyBillRequest(month)
                        if _item_key(item(city, "rider_monthly", request.start, request.end)) not in requested_keys:
                            continue
                        monthly_plan = SimpleNamespace(**vars(plan), month=month)
                        def monthly():
                            directory = raw / "rider_monthly" / month
                            context.update(raw=directory, kind="rider_monthly")
                            manifest = runner.monthly(monthly_plan, directory)
                            set_phase("validating")
                            source = _download_file(manifest, directory, "rider_monthly", monthly_plan)
                            clean_rider_bill(source, directory / "validated.csv", monthly_plan)
                            desc = item(city, "rider_monthly", request.start, request.end)
                            if "rider_monthly" in config.get("datasets", ()) and getattr(runner, "client", None) is not None:
                                desc["_activity_trace"] = {
                                    "city": city, "agency_id": plan.agency_id,
                                    "month": month, "client": runner.client,
                                    "cache": getattr(runner, "activity_cache", None),
                                }
                            return [publish(source, output, desc)]
                        run_step([item(city, "rider_monthly", request.start, request.end)], monthly)
                order_selected = [key for key in ("fraud", "problem") if key in city_selected]
                if order_selected:
                    finalize_order_jobs(ready_only=True)
                    finalize_order_jobs(max_pending=1)
                    order_items = [item(city, key) for key in order_selected]
                    if (order_pool is not None and resume_order_sources.get(city) is None
                            and hasattr(runner, "orders_batch")):
                        def prepare_orders(city=city, raw=raw, output=output, plan=plan,
                                           order_selected=order_selected, order_items=order_items):
                            context.update(raw=raw / "issue_orders", kind="issue_orders", resuming=False)
                            from issue_rules import IssueRuleError, config_for as issue_rule_config
                            try:
                                issue_rules_for_city = {city: issue_rule_config(city)}
                            except IssueRuleError as error:
                                raise BillCollectionError(f"问题单判定规则无法读取：{error}") from None
                            from order_pipeline import OrderPipeline
                            def progress(value):
                                update_item({"status": "running", "phase": current_phase, "_run_event": True,
                                             "order_progress": value})
                            order_cache_path = _order_batch_cache_path(config.get("owner"))
                            resume_batch_cache = bool(config.get("_resume_batch_cache"))
                            pipeline = OrderPipeline(raw, plan, set(order_selected), order_cache_path, cancelled, progress,
                                                     refresh=not resume_batch_cache)
                            pipeline.collect_platform(runner)
                            generated = raw / "order_processed"
                            generated.mkdir(exist_ok=True)
                            separation_include = separation_filter.filter_direction(config)
                            selected_kinds = {DATASETS[k] for k in order_selected}
                            payroll_internal = bool(config.get('_payroll_child_internal'))
                            include_problem_detail = bool(config.get('_payroll_include_problem_detail'))
                            export_all_city_send = bool(config.get('_payroll_export_all_city_send'))
                            fut = order_pool.submit(
                                pipeline.finish_and_generate,
                                generated, selected_kinds, separation_include, issue_rules_for_city,
                                problem_csv_only=payroll_internal and not include_problem_detail,
                                export_all_city_send=export_all_city_send,
                            )
                            order_jobs.append({
                                "city": city, "raw": raw, "output": output, "generated": generated,
                                "plan": plan, "order_selected": list(order_selected),
                                "items": order_items, "separation_include": separation_include,
                                "pipeline": pipeline, "future": fut,
                            })
                        run_prepare(order_items, prepare_orders)
                    else:
                        def orders():
                            source_dir = resume_order_sources.get(city)
                            context.update(raw=raw / "issue_orders", kind="issue_orders", resuming=source_dir is not None)
                            pipeline, prepared = None, None
                            if source_dir is not None:
                                source_dir = Path(source_dir).resolve()
                                if source_dir.is_relative_to(root) or not source_dir.is_dir():
                                    raise BillCollectionError("原运单恢复目录无效")
                                progress_log("[恢复] 复用原运单与报告文件，不重新提交导出")
                                from fengshen_http_reports import order_recovery_batches
                                batches = order_recovery_batches(plan, source_dir)
                                downloads = runner.resume_orders(plan, raw / "issue_orders", set(order_selected), source_dir)
                            elif hasattr(runner, "orders_batch"):
                                from order_pipeline import OrderPipeline
                                def progress(value):
                                    update_item({"status": "running", "phase": current_phase, "_run_event": True,
                                                 "order_progress": value})
                                order_cache_path = _order_batch_cache_path(config.get("owner"))
                                resume_batch_cache = bool(config.get("_resume_batch_cache"))
                                pipeline = OrderPipeline(raw, plan, set(order_selected), order_cache_path, cancelled, progress,
                                                         refresh=not resume_batch_cache)
                                downloads, prepared, batches = pipeline.collect(runner)
                            else:
                                downloads = runner.orders(plan, raw / "issue_orders", set(order_selected))
                                batches = [(manifest["start"], manifest["end"]) for manifest in downloads]
                            # 远程运单/奖惩采集已全部结束；若本任务不再有其他远程接口请求，立即释放平台通道锁
                            if len(config.get("cities") or ()) == 1 and set(city_selected).issubset({"problem", "fraud"}):
                                from download_pipeline import release_collection_for_local_work
                                release_collection_for_local_work()
                            set_phase("validating")
                            generated = raw / "order_processed"
                            generated.mkdir(exist_ok=pipeline is not None)
                            from order_metrics import measurements
                            timings = pipeline.metrics.setdefault("timings", {}) if pipeline is not None else {}
                            separation_include = separation_filter.filter_direction(config)
                            from issue_rules import IssueRuleError, config_for as issue_rule_config
                            try:
                                issue_rules_for_city = {city: issue_rule_config(city)}
                            except IssueRuleError as error:
                                raise BillCollectionError(f"问题单判定规则无法读取：{error}") from None
                            with measurements(timings):
                                result = prepare_order_files(
                                    downloads, raw, generated, plan, batches,
                                    selected_kinds={DATASETS[k] for k in order_selected},
                                    separation_include=separation_include,
                                    issue_rules=issue_rules_for_city,
                                    problem_csv_only=bool(config.get('_payroll_child_internal')) and not bool(config.get('_payroll_include_problem_detail')),
                                    export_all_city_send=bool(config.get('_payroll_export_all_city_send')),
                                    **({"prepared_slices": prepared} if prepared is not None else {}))
                            if pipeline is not None:
                                pipeline.complete()
                            proof = result.get("问题单", {}).get("separation_filter")
                            if proof:
                                summary = proof["summary"]
                                progress_log(
                                    f"[过滤] {city} problem 取分离站点过滤"
                                    f"（{'仅保留' if separation_include else '排除'}）："
                                    f"{summary['rows_before']} → {summary['rows_after']} 行")
                            staged = []
                            for kind in order_selected:
                                if kind == "problem":
                                    paths = problem_paths(generated, city)
                                    is_payroll_internal = bool(config.get('_payroll_child_internal'))
                                    if (not is_payroll_internal) or bool(config.get('_payroll_include_problem_detail')):
                                        for role, key in (("problem_detail", "detail"),
                                                          ("problem_summary", "summary")):
                                            staged.append(publish(
                                                paths[key], output,
                                                {**item(city, kind), "artifact_role": role, "pre_formatted": True,
                                                 **({"record_hidden": True} if is_payroll_internal else {}),
                                                 **({"skip_excel_format": True} if role == "problem_detail" else {}),
                                                 "filename": _problem_deliverable_filename(city, plan.start, plan.end, role)}))
                                    # Payroll reads the original eight-column CSV; it is not a user deliverable.
                                    staged.append(publish(
                                        paths["csv"], output,
                                        {**item(city, kind), "record_hidden": True, "pre_formatted": True}))
                                else:
                                    source = generated / (city + "-" + DATASETS[kind] + "_auto.csv")
                                    staged.append(publish(source, output, item(city, kind)))
                            _log_order_business_summary(city, plan, result, pipeline, staged, progress_log)
                            return staged
                        run_step(order_items, orders)
                if "delivery_waybill" in city_selected:
                    def waybill():
                        from waybill_workbook import merge_waybill_workbooks, write_waybill_workbook
                        directory = raw / "delivery_waybill"
                        context.update(raw=directory, kind="delivery_waybill")
                        directory.mkdir(parents=True, exist_ok=True)
                        source_dir = resume_waybill_sources.get(city)
                        if source_dir is not None:
                            source_dir = Path(source_dir).resolve()
                            if source_dir.is_relative_to(root) or not source_dir.is_dir():
                                raise BillCollectionError("原运单恢复目录无效")
                            progress_log("[恢复] 复用已下载的运单原始文件，不重新提交导出")
                            sources = []
                            wb_span = 7 if config.get("waybill_all_city_send") else 5
                            for first, last in date_batches(plan.start, plan.end,
                                                            today=dt.date.fromisoformat(plan.end),
                                                            span=wb_span):
                                batch_dir = source_dir / (first + "_" + last)
                                manifest = json.loads((batch_dir / "manifest.json").read_text(encoding="utf-8"))
                                for entry in manifest["files"]:
                                    sources.append(batch_dir / entry["path"])
                            set_phase("validating")
                        else:
                            downloads = runner.waybills_created(
                                plan, directory, all_city_send=bool(config.get("waybill_all_city_send")))
                            set_phase("validating")
                            sources = []
                            for manifest in downloads:
                                batch_fields = dict(vars(plan))
                                batch_fields.update(start=manifest["start"], end=manifest["end"])
                                batch_plan = SimpleNamespace(**batch_fields)
                                sources.append(_download_file(
                                    manifest, directory / (manifest["start"] + "_" + manifest["end"]),
                                    "delivery_waybill", batch_plan))
                        from download_pipeline import reserve_local_work
                        reserve_local_work()
                        tmp = directory / ('.成品_' + uuid.uuid4().hex + '.xlsx')
                        try:
                            progress_log(f"[生成] 正在生成运单成品：{len(sources)} 批原始文件")
                            if len(sources) == 1:
                                generated = write_waybill_workbook(sources[0], tmp, lambda: _checkpoint(cancelled))
                            else:
                                generated = merge_waybill_workbooks(sources, tmp, lambda: _checkpoint(cancelled))
                            progress_log(f"[生成] 运单成品已生成：{generated['rows']} 行")
                            return [publish(tmp, output, item(city, "delivery_waybill"))]
                        finally:
                            tmp.unlink(missing_ok=True)
                    run_step([item(city, "delivery_waybill")], waybill)
                if "receive_account" in city_selected:
                    for month in config["months"]:
                        request = MonthlyBillRequest(month)
                        if _item_key(item(city, "receive_account", request.start, request.end)) not in requested_keys:
                            continue
                        account_plan = SimpleNamespace(city=city, agency_id=plan.agency_id,
                                                       start=request.start, end=request.end, month=month)
                        def receive_account():
                            directory = raw / "receive_account" / month
                            context.update(raw=directory, kind="receive_account")
                            info = runner.rider_source(account_plan, directory, "receive_account")
                            set_phase("validating")
                            source = _rider_source_file(info, directory, "receive_account", account_plan)
                            return [publish(source, output,
                                            item(city, "receive_account", request.start, request.end))]
                        run_step([item(city, "receive_account", request.start, request.end)], receive_account)
                if "rider_info" in city_selected:
                    info_plan = SimpleNamespace(**vars(plan), month=plan.start[:7])
                    def rider_info():
                        directory = raw / "rider_info"
                        context.update(raw=directory, kind="rider_info")
                        info = runner.rider_source(info_plan, directory, "rider_info")
                        set_phase("validating")
                        source = _rider_source_file(info, directory, "rider_info", info_plan)
                        return [publish(source, output, item(city, "rider_info"))]
                    run_step([item(city, "rider_info")], rider_info)
                if "goods_rent" in city_selected:
                    rent_plan = SimpleNamespace(**vars(plan), month=plan.start[:7],
                                                **{key: config[key] for key in ('include_separation', 'exclude_separation') if key in config})
                    def goods_rent():
                        directory = raw / "goods_rent"
                        context.update(raw=directory, kind="goods_rent")
                        info = runner.goods_rent(rent_plan, directory)
                        set_phase("validating")
                        source = _rider_source_file(info, directory, "goods_rent", rent_plan)
                        return [publish(source, output, item(city, "goods_rent"))]
                    run_step([item(city, "goods_rent")], goods_rent)
                if "salary_plan_binding" in city_selected:
                    bind_plan = SimpleNamespace(**vars(plan), month=plan.start[:7],
                                                **{key: config[key] for key in ('include_separation', 'exclude_separation') if key in config})
                    def salary_plan_binding():
                        directory = raw / "salary_plan_binding"
                        context.update(raw=directory, kind="salary_plan_binding")
                        info = runner.salary_plan_binding(bind_plan, directory)
                        set_phase("validating")
                        source = _rider_source_file(info, directory, "salary_plan_binding", bind_plan)
                        return [publish(source, output, item(city, "salary_plan_binding"))]
                    run_step([item(city, "salary_plan_binding")], salary_plan_binding)
                if "rider_activity_detail" in city_selected:
                    def rider_activity_detail():
                        directory = raw / "rider_activity_detail"
                        context.update(raw=directory, kind="rider_activity_detail")
                        source = runner.rider_activity_detail(plan, directory)
                        set_phase("validating")
                        return [publish(source, output, item(city, "rider_activity_detail"))]
                    run_step([item(city, "rider_activity_detail")], rider_activity_detail)
                if OFFLINE_REFERRALS_DATASET in city_selected:
                    def offline_referrals_city():
                        from fengshen_invite_enrichment import (
                            filter_offline_referrals,
                            load_or_fetch_offline_referrals,
                            write_offline_referrals_workbook,
                        )
                        directory = raw / "offline_referrals"
                        context.update(raw=directory, kind=OFFLINE_REFERRALS_DATASET)
                        all_months_off = config.get('invitation_all_months') is not False
                        target_months_off = None if all_months_off else set(config.get('months') or [config['start'][:7]])
                        enr = getattr(getattr(runner, "activity_cache", None), "enrichment_ctx", None)
                        if enr is not None:
                            city_rows = enr.get_offline_referrals(city=city, target_months=target_months_off)
                        else:
                            all_off = load_or_fetch_offline_referrals(root, cancelled=cancelled, log=progress_log)
                            city_rows = filter_offline_referrals(all_off, city=city, target_months=target_months_off)
                        out_path = write_offline_referrals_workbook(directory / "result.xlsx", city_rows)
                        set_phase("validating")
                        return [publish(out_path, output, item(city, OFFLINE_REFERRALS_DATASET))]
                    run_step([item(city, OFFLINE_REFERRALS_DATASET)], offline_referrals_city)
                if "rider_detail" in city_selected:
                    detail_plan = SimpleNamespace(**vars(plan), month=plan.start[:7])
                    def rider_detail():
                        directory = raw / "rider_detail"
                        city_source = resume_sources.get(city, resume_source)
                        context.update(raw=directory, kind="rider_detail", resuming=city_source is not None or bool(resume_from))
                        if city_source is not None or resume_from:
                            if city_source is not None:
                                # Only the task manager creates this trusted path;
                                # the original run may be in another archive month.
                                source_dir = Path(city_source).resolve()
                                if source_dir.is_relative_to(root) or not source_dir.is_dir():
                                    raise BillCollectionError("原明细任务恢复目录无效")
                            else:
                                # Compatibility for existing direct service callers.
                                previous = (root.parent / resume_from).resolve()
                                source_dir = (previous / plan.agency_id / "raw" / "rider_detail").resolve()
                                if previous == root or not previous.is_relative_to(root.parent) or not source_dir.is_relative_to(previous):
                                    raise BillCollectionError("原明细任务恢复路径无效")
                            progress_log("[恢复] 仅查询原平台导出任务并下载，不重新提交导出")
                            info = runner.resume_detail(detail_plan, directory, source_dir)
                        else:
                            info = runner.rider_source(detail_plan, directory, "rider_detail")
                        set_phase("validating")
                        source = _rider_source_file(info, directory, "rider_detail", detail_plan)
                        return [publish(source, output,
                                        item(city, "rider_detail"))]
                    run_step([item(city, "rider_detail")], rider_detail)
                if "abnormal_followup" in city_selected:
                    # 跟进表要读本任务的支付绑定成品；多城进程池开启时合并为同子进程流水线并行执行。
                    from binding_download import month_periods as _followup_month_periods
                    from abnormal_followup import (
                        FOLLOWUP_MODE_PARTTIME,
                        generate_abnormal_followup,
                        normalize_followup_mode,
                    )
                    followup_mode = normalize_followup_mode(config.get('followup_mode'))
                    parttime_followup = followup_mode == FOLLOWUP_MODE_PARTTIME

                    def _find_published_source(dataset, city_name=city, month_key=None):
                        for entry in files:
                            if entry.get('dataset') != dataset:
                                continue
                            if entry.get('city') not in (city_name, ALL_CITIES):
                                continue
                            if dataset in ("payment_binding", "rider_monthly") \
                                    and entry.get('start', '')[:7] != month_key:
                                continue
                            source = (root / entry['relative_path']).resolve()
                            if source.is_file():
                                return source
                        raise BillCollectionError(
                            f"异常骑手跟进缺少来源资料：{DATASETS.get(dataset, dataset)}")

                    for month, first, last in _followup_month_periods(config['start'], config['end']):
                        if (city, month) in failed_batch_keys:
                            continue
                        followup_desc = item(city, "abnormal_followup", first, last)
                        if _item_key(followup_desc) not in requested_keys:
                            continue
                        if binding_pool is not None:
                            deferred = deferred_followup_bindings.pop((city, month), None)
                            if deferred is None:
                                def missing_binding(followup_desc=followup_desc):
                                    raise BillCollectionError(
                                        f"异常骑手跟进缺少来源资料：{DATASETS.get('payment_binding', 'payment_binding')}")
                                run_step([followup_desc], missing_binding)
                                continue
                            try:
                                ub_file = None if parttime_followup else _find_published_source("rider_monthly", city, month)
                                goods_file = None if parttime_followup else _find_published_source("goods_rent", city, month)
                                price_file = _find_published_source("lcmdr_part_price", city, month)
                                archive_file = _find_published_source("lcmdr_archive", city, month)
                            except Exception as missing_exc:
                                from binding_generation_worker import generate_binding_process
                                b_fut = binding_pool.submit(generate_binding_process, deferred['spec'])
                                def b_gen(b_fut=b_fut):
                                    res = b_fut.result()
                                    if res.get('error'):
                                        raise BillCollectionError(res['error'])
                                    return (Path(res['file']), res['stats'], res['logs'],
                                            res.get('filter_seconds', 0.0))
                                binding_jobs.append({
                                    'description': deferred['description'],
                                    'output': deferred['output'],
                                    'directory': deferred['directory'],
                                    'generate': b_gen,
                                    'logs': None,
                                    'future': b_fut,
                                    'process': True,
                                })
                                finalize_binding_jobs(city, month)
                                def fail_missing(missing_exc=missing_exc):
                                    raise missing_exc
                                run_step([followup_desc], fail_missing)
                                continue
                            from binding_generation_worker import generate_binding_and_followup_process
                            generated_dir = raw / "abnormal_followup"
                            combined_spec = {
                                **deferred['spec'],
                                'ub_file': str(ub_file) if ub_file is not None else None,
                                'price_file': str(price_file),
                                'archive_file': str(archive_file),
                                'goods_file': str(goods_file) if goods_file is not None else None,
                                'followup_dir': str(generated_dir),
                                'followup_mode': followup_mode,
                                'stamp': config.get('archive_created_at'),
                            }
                            fut = binding_pool.submit(generate_binding_and_followup_process, combined_spec)
                            followup_jobs.append({
                                **deferred,
                                'followup_description': followup_desc,
                                'followup_dir': generated_dir,
                                'future': fut,
                            })
                            finalize_followup_jobs(ready_only=True)
                        else:
                            finalize_binding_jobs(city, month)
                            def abnormal(month=month, first=first, last=last, followup_desc=followup_desc):
                                binding_file = _find_published_source("payment_binding", city, month)
                                ub_file = None if parttime_followup else _find_published_source("rider_monthly", city, month)
                                goods_file = None if parttime_followup else _find_published_source("goods_rent", city, month)
                                price_file = _find_published_source("lcmdr_part_price", city, month)
                                archive_file = _find_published_source("lcmdr_archive", city, month)
                                generated_dir = raw / "abnormal_followup"
                                generated_dir.mkdir(parents=True, exist_ok=True)
                                context.update(raw=generated_dir, kind="abnormal_followup")
                                set_phase("generating")
                                exchange = binding_tables.pop((city, month), None)
                                try:
                                    with generation_context(shared_cache(), exchange):
                                        generated = generate_abnormal_followup(
                                            binding_file, ub_file, price_file, archive_file, goods_file,
                                            city, month, generated_dir, log=progress_log, cancelled=cancelled,
                                            stamp=config.get('archive_created_at'),
                                            followup_mode=followup_mode)
                                finally:
                                    if exchange is not None:
                                        exchange.clear()
                                return [publish(generated, output, followup_desc)]
                            run_step([followup_desc], abnormal)
                if "deduction_rebind" in city_selected:
                    from binding_download import month_periods as _rebind_month_periods
                    from deduction_rebind import generate_deduction_rebind

                    def _find_rebind_source(dataset, city_name=city, month_key=None):
                        for entry in files:
                            if entry.get('dataset') != dataset:
                                continue
                            if entry.get('city') != city_name:
                                continue
                            if dataset == "rider_monthly" and entry.get('start', '')[:7] != month_key:
                                continue
                            source = (root / entry['relative_path']).resolve()
                            if source.is_file():
                                return source
                        raise BillCollectionError(
                            f"扣款方案换绑情况缺少来源资料：{DATASETS.get(dataset, dataset)}")

                    for month, first, last in _rebind_month_periods(config['start'], config['end']):
                        if (city, month) in failed_batch_keys:
                            continue
                        rebind_desc = item(city, "deduction_rebind", first, last)
                        if _item_key(rebind_desc) not in requested_keys:
                            continue

                        def deduction_rebind_step(month=month, first=first, last=last, rebind_desc=rebind_desc):
                            detail_file = _find_rebind_source("rider_detail", city, month)
                            binding_file = _find_rebind_source("salary_plan_binding", city, month)
                            ub_file = _find_rebind_source("rider_monthly", city, month)
                            generated_dir = raw / "deduction_rebind" / month
                            generated_dir.mkdir(parents=True, exist_ok=True)
                            context.update(raw=generated_dir, kind="deduction_rebind")
                            set_phase("generating")
                            generated, _stats = generate_deduction_rebind(
                                detail_file, ub_file, city, month, first, last,
                                generated_dir, binding_file=binding_file,
                                stamp=config.get('archive_created_at'),
                                cancelled=cancelled, log=progress_log)
                            return [publish(generated, output, rebind_desc)]
                        run_step([rebind_desc], deduction_rebind_step)
            detail_cities = {value["city"] for value in requested if value["dataset"] == "rider_detail"}
            detail_files = {entry.get("city"): entry for entry in files if entry.get("dataset") == "rider_detail"}
            detail_items = [value for value in requested if value["dataset"] == "rider_detail"]
            if len(detail_cities) > 1 and detail_cities <= set(detail_files) and "rider_detail" not in auto_dependency_datasets:
                def merge_rider_details():
                    pairs = [(value["city"], root / detail_files[value["city"]]["relative_path"])
                             for value in detail_items]
                    set_phase("publishing")
                    progress_log(f"[合并] 正在合并骑手数据明细（{len(pairs)} 个城市）…")
                    merged_dir = root / "原始资料" / "骑手数据明细合并"
                    merged_dir.mkdir(parents=True, exist_ok=True)
                    from download_pipeline import reserve_local_work
                    reserve_local_work()
                    tmp = merged_dir / ('.合并_' + uuid.uuid4().hex + '.csv')
                    merge_rider_detail_csv(pairs, tmp)
                    merged = publish(tmp, root, {**detail_items[0], "city": "多城市",
                                                 "pre_formatted": True})
                    files.append(merged)
                    checkpoint_manifest()
                    progress_log(f"[合并] 骑手数据明细：{len(pairs)} 个城市合并为一份成品")
                merge_rider_details()
            waybill_cities = {value["city"] for value in requested if value["dataset"] == "delivery_waybill"}
            waybill_files = {entry.get("city"): entry for entry in files if entry.get("dataset") == "delivery_waybill"}
            waybill_items = [value for value in requested if value["dataset"] == "delivery_waybill"]
            if len(waybill_cities) > 1 and waybill_cities <= set(waybill_files):
                def merge_waybills():
                    from waybill_workbook import merge_waybill_workbooks
                    sources = [root / waybill_files[value["city"]]["relative_path"]
                               for value in waybill_items]
                    set_phase("publishing")
                    progress_log(f"[合并] 正在合并运单数据（{len(sources)} 个城市）…")
                    merged_dir = root / "原始资料" / "运单数据合并"
                    merged_dir.mkdir(parents=True, exist_ok=True)
                    from download_pipeline import reserve_local_work
                    reserve_local_work()
                    tmp = merged_dir / ('.合并_' + uuid.uuid4().hex + '.xlsx')
                    try:
                        merge_waybill_workbooks(sources, tmp, lambda: _checkpoint(cancelled))
                        merged = publish(tmp, root, {**waybill_items[0], "city": "多城市",
                                                     "pre_formatted": True})
                        files.append(merged)
                        checkpoint_manifest()
                        progress_log(f"[合并] 运单数据：{len(sources)} 个城市合并为一份成品")
                    finally:
                        tmp.unlink(missing_ok=True)
                merge_waybills()
            for deferred in list(deferred_followup_bindings.values()):
                from binding_generation_worker import generate_binding_process
                b_fut = binding_pool.submit(generate_binding_process, deferred['spec'])
                def _b_gen(b_fut=b_fut):
                    res = b_fut.result()
                    if res.get('error'):
                        raise BillCollectionError(res['error'])
                    return (Path(res['file']), res['stats'], res['logs'], res.get('filter_seconds', 0.0))
                binding_jobs.append({
                    'description': deferred['description'], 'output': deferred['output'],
                    'directory': deferred['directory'], 'generate': _b_gen,
                    'logs': None, 'future': b_fut, 'process': True,
                })
            deferred_followup_bindings.clear()
            finalize_order_jobs()
            finalize_binding_jobs()
            finalize_followup_jobs()
        finally:
            if cancelled.is_set() and binding_cancel_path:
                Path(binding_cancel_path).touch(exist_ok=True)
            if order_pool is not None:
                order_pool.shutdown(wait=True, cancel_futures=True)
            for job in order_jobs:
                job['pipeline'].close()
            if source_pool is not None:
                source_pool.shutdown(wait=True, cancel_futures=True)
            if materials_pool is not None:
                materials_pool.shutdown(wait=True, cancel_futures=True)
            if binding_pool is not None:
                binding_pool.shutdown(wait=True, cancel_futures=True)
            if binding_cancel_path:
                Path(binding_cancel_path).unlink(missing_ok=True)
            for exchange in binding_tables.values():
                if exchange is not None:
                    exchange.clear()
    if INVITATIONS in config.get("datasets", ()) and len(config.get("cities", ())) > 1:
        inv_entries = [
            f for f in files
            if f.get("dataset") == INVITATIONS and f.get("artifact_role") != "summary"
        ]
        if len(inv_entries) > 1 and not any(f.get("dataset") == "invitation_summary" for f in files):
            from invitation_summary import merge_invitation_workbooks
            from download_pipeline import reserve_local_work
            reserve_local_work()
            progress_log(f"[汇总] 正在生成多城市邀请记录汇总：{len(inv_entries)} 个城市")
            summary_path = root / "merchant_sources" / "invitation_summary.xlsx"
            summary_path.parent.mkdir(parents=True, exist_ok=True)
            proof = merge_invitation_workbooks(
                [root / e["relative_path"] for e in inv_entries],
                summary_path,
                {"商家编号": "多个城市", "站点范围": "全部可见站点", "日期范围": f"{config['start']} 至 {config['end']}"},
            )
            summary_item = {
                **inv_entries[0],
                "city": "多城市",
                "dataset": "invitation_summary",
                "artifact_role": "summary",
            }
            files.append(publish(summary_path, root, summary_item))
            checkpoint_manifest()
            progress_log(f"[汇总] 邀请记录汇总已生成：{proof['rows']} 行")
    if OFFLINE_REFERRALS_DATASET in config.get("datasets", ()) and len(config.get("cities", ())) > 1:
        off_entries = [
            f for f in files
            if f.get("dataset") == OFFLINE_REFERRALS_DATASET and f.get("artifact_role") != "summary"
        ]
        if len(off_entries) > 1:
            from fengshen_excel_fast import fast_read_xlsx_sheet
            from fengshen_invite_enrichment import write_offline_referrals_workbook
            from download_pipeline import reserve_local_work
            reserve_local_work()
            merged_off = []
            for e in off_entries:
                _, srows = fast_read_xlsx_sheet(root / e["relative_path"], sheet_index=0)
                for r in (srows[1:] if srows else []):
                    if any(v not in (None, "") for v in r):
                        merged_off.append(list(r))
            merged_off.sort(key=lambda r: (str(r[2] or "")[:10], str(r[3] or "")), reverse=True)
            summary_path = root / "原始资料" / "线下内推汇总.xlsx"
            write_offline_referrals_workbook(summary_path, merged_off)
            summary_item = {
                "city": "多城市汇总",
                "dataset": OFFLINE_REFERRALS_DATASET,
                "start": config["start"],
                "end": config["end"],
                "artifact_role": "summary",
            }
            files.append(publish(summary_path, root, summary_item))
            checkpoint_manifest()
            progress_log(f"[汇总] 线下内推多城市汇总已生成：{len(merged_off)} 行")
    if "rider_activity_detail" in config.get("datasets", ()) and len(config.get("cities", ())) > 1:
        act_entries = [
            f for f in files
            if f.get("dataset") == "rider_activity_detail" and f.get("artifact_role") != "summary"
        ]
        if len(act_entries) > 1:
            from fengshen_activity_board import merge_rider_activity_workbooks
            from download_pipeline import reserve_local_work
            reserve_local_work()
            progress_log(f"[汇总] 正在生成多城市骑士活动明细汇总：{len(act_entries)} 个城市")
            summary_path = root / "原始资料" / "骑士活动明细汇总.xlsx"
            summary_path.parent.mkdir(parents=True, exist_ok=True)
            proof = merge_rider_activity_workbooks(
                [root / e["relative_path"] for e in act_entries],
                summary_path,
                {"商家编号": "多个城市", "日期范围": f"{config['start']} 至 {config['end']}"},
            )
            summary_item = {
                "city": "多城市汇总",
                "dataset": "rider_activity_detail",
                "start": config["start"],
                "end": config["end"],
                "artifact_role": "summary",
            }
            files.append(publish(summary_path, root, summary_item))
            checkpoint_manifest()
            progress_log(f"[汇总] 骑士活动明细汇总已生成：{proof['rows']} 行")
    _build_multi_city_summaries()
    return files
