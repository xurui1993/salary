"""定时采集调度器与历史月度备份索引。

职责：
1. 持久化管理定时下载计划（SQLite），预置两套月初整月备份计划（业务报表 3 项 + 风神核算底座 5 项）。
2. 后台守护线程按北京时间（Asia/Shanghai）巡检到期计划，支持关机/重启漏跑当期自动补跑。
3. 维护全平台月度历史备份索引表（historical_backups），供兼职核算在风神超期（>2个月）或抓取失败时自动复用。
4. 权限控制：所有已登录成员可只读查看；新建/编辑/启停/删除/手动执行仅管理员可操作。
"""
from __future__ import annotations

import calendar
from contextlib import contextmanager
import datetime as dt
import json
from pathlib import Path
import sqlite3
import threading
import time
import uuid

from fastapi import APIRouter, HTTPException, Request

from parttime_source import ROOT

SHANGHAI = dt.timezone(dt.timedelta(hours=8))
router = APIRouter(prefix='/api/workbench/schedules')

DB_PATH = Path(ROOT) / 'backend' / '.local_downloads' / 'scheduled_downloads.sqlite3'
_LOCK = threading.RLock()
_SCHEDULER_THREAD: threading.Thread | None = None
_STOP_EVENT = threading.Event()
_CHECK_INTERVAL_SECONDS = 20

DEFAULT_PRESETS = (
    {
        'preset_key': 'monthly_reports',
        'name': '月度专项报表定时下载',
        'description': '每月自动下载全部城市上月整月的问题单、骑手支付绑定与异常跟进，并生成多城市汇总表',
        'enabled': 1,
        'schedule_type': 'monthly',
        'day_of_month': 1,
        'day_of_week': 1,
        'run_time': '02:00',
        'period_mode': 'previous_month',
        'city_mode': 'all',
        'cities': [],
        'datasets': ['problem', 'payment_binding', 'abnormal_followup'],
        'catch_up_missed': 1,
    },
    {
        'preset_key': 'monthly_payroll_backup',
        'name': '风神核算底座月度备份',
        'description': '每月自动备份全部城市上月整月的风神配送费、违规扣款、骑手月度UB账单、欺诈单与价格档案，供兼职核算超期时自动复用历史数据',
        'enabled': 1,
        'schedule_type': 'monthly',
        'day_of_month': 1,
        'day_of_week': 1,
        'run_time': '03:00',
        'period_mode': 'previous_month',
        'city_mode': 'all',
        'cities': [],
        'datasets': ['delivery_fee', 'penalty', 'rider_monthly', 'fraud', 'lcmdr_part_price'],
        'catch_up_missed': 1,
    },
)

SCHEDULABLE_DATASET_GROUPS = (
    {
        'group': 'reports',
        'label': '业务专项报表',
        'items': [
            {'id': 'problem', 'label': '问题单'},
            {'id': 'payment_binding', 'label': '骑手支付绑定'},
            {'id': 'abnormal_followup', 'label': '异常跟进'},
            {'id': 'abnormal_riders', 'label': '异常名单'},
        ],
    },
    {
        'group': 'fengshen',
        'label': '风神核算底座',
        'items': [
            {'id': 'delivery_fee', 'label': '配送费'},
            {'id': 'penalty', 'label': '违规扣款'},
            {'id': 'rider_monthly', 'label': '骑手月度 UB 账单'},
            {'id': 'fraud', 'label': '欺诈单'},
            {'id': 'receive_account', 'label': '骑手风神绑定'},
            {'id': 'rider_detail', 'label': '骑手数据明细'},
            {'id': 'rider_info', 'label': '骑手信息导出'},
            {'id': 'goods_rent', 'label': '物资租用登记'},
            {'id': 'baize_employees', 'label': '天津商翼'},
        ],
    },
    {
        'group': 'lanorange_mdr',
        'label': '蓝橙',
        'items': [
            {'id': 'lcmdr_archive', 'label': '骑手档案（蓝橙）'},
            {'id': 'lcmdr_exit', 'label': '骑手离职（蓝橙）'},
            {'id': 'lcmdr_batch_exit', 'label': '批量离职（蓝橙）'},
            {'id': 'lcmdr_exit_report', 'label': '离职报备（蓝橙）'},
            {'id': 'lcmdr_leave', 'label': '骑手请假（蓝橙）'},
            {'id': 'lcmdr_type_change', 'label': '骑手兼全职变更（蓝橙）'},
            {'id': 'lcmdr_commission_proxy', 'label': '佣金代领（蓝橙）'},
            {'id': 'lcmdr_part_price', 'label': '兼职价格档案（蓝橙）'},
        ],
    },
    {
        'group': 'other',
        'label': '小象灯塔',
        'items': [
            {'id': 'rider_daily', 'label': '日维度骑手分析（灯塔）'},
            {'id': 'rider_archive', 'label': '骑手档案（灯塔）'},
        ],
    },
)


def _now_utc_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _now_shanghai() -> dt.datetime:
    return dt.datetime.now(SHANGHAI)


def _parse_hhmm(value: str) -> tuple[int, int]:
    parts = str(value or '02:00').strip().split(':')
    if len(parts) != 2:
        raise ValueError('执行时间格式需为 HH:MM（如 02:00）')
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError('执行时间超出有效范围（00:00 ~ 23:59）')
    return hour, minute


def _month_bounds(year: int, month: int) -> tuple[dt.date, dt.date]:
    last_day = calendar.monthrange(year, month)[1]
    return dt.date(year, month, 1), dt.date(year, month, last_day)


def compute_target_period(
    period_mode: str,
    now_sh: dt.datetime | None = None,
    override_month: str | None = None,
) -> tuple[str, str, str]:
    """计算目标业务账期，返回 (period_label, start_iso, end_iso)。"""
    now_sh = now_sh or _now_shanghai()
    if override_month:
        text = str(override_month).strip()
        if len(text) != 7 or text[4] != '-':
            raise ValueError('指定月份格式需为 YYYY-MM')
        year, month = int(text[:4]), int(text[5:7])
        first, last = _month_bounds(year, month)
        return f'{year:04d}-{month:02d}', first.isoformat(), last.isoformat()

    mode = period_mode or 'previous_month'
    today = now_sh.date()
    if mode == 'previous_month':
        if today.month == 1:
            year, month = today.year - 1, 12
        else:
            year, month = today.year, today.month - 1
        first, last = _month_bounds(year, month)
        return f'{year:04d}-{month:02d}', first.isoformat(), last.isoformat()
    if mode == 'current_month':
        first = dt.date(today.year, today.month, 1)
        return f'{today.year:04d}-{today.month:02d}', first.isoformat(), today.isoformat()
    if mode == 'yesterday':
        yday = today - dt.timedelta(days=1)
        return yday.isoformat(), yday.isoformat(), yday.isoformat()
    raise ValueError(f'不支持的账期模式：{mode}')


def compute_current_slot(job: dict, now_sh: dt.datetime | None = None) -> tuple[str, dt.datetime]:
    """返回当前周期对应的计划触发槽位 (slot_key, scheduled_dt_shanghai)。"""
    now_sh = now_sh or _now_shanghai()
    hour, minute = _parse_hhmm(job.get('run_time', '02:00'))
    stype = job.get('schedule_type', 'monthly')

    if stype == 'monthly':
        dom = max(1, min(28, int(job.get('day_of_month') or 1)))
        last_day = calendar.monthrange(now_sh.year, now_sh.month)[1]
        scheduled = dt.datetime(now_sh.year, now_sh.month, min(dom, last_day), hour, minute, tzinfo=SHANGHAI)
        return f'{now_sh.year:04d}-{now_sh.month:02d}', scheduled

    if stype == 'weekly':
        dow = max(1, min(7, int(job.get('day_of_week') or 1)))  # 1=Mon..7=Sun
        iso_year, iso_week, iso_day = now_sh.isocalendar()
        monday = now_sh.date() - dt.timedelta(days=iso_day - 1)
        target_day = monday + dt.timedelta(days=dow - 1)
        scheduled = dt.datetime(target_day.year, target_day.month, target_day.day, hour, minute, tzinfo=SHANGHAI)
        return f'{iso_year:04d}-W{iso_week:02d}', scheduled

    # daily
    scheduled = dt.datetime(now_sh.year, now_sh.month, now_sh.day, hour, minute, tzinfo=SHANGHAI)
    return now_sh.date().isoformat(), scheduled


def compute_next_run_at(job: dict, now_sh: dt.datetime | None = None) -> str:
    """计算下一次预计触发时间（ISO8601 +08:00）。"""
    if not job.get('enabled'):
        return ''
    now_sh = now_sh or _now_shanghai()
    hour, minute = _parse_hhmm(job.get('run_time', '02:00'))
    stype = job.get('schedule_type', 'monthly')
    slot_key, scheduled = compute_current_slot(job, now_sh)

    if now_sh < scheduled and job.get('last_run_period') != slot_key:
        return scheduled.isoformat()

    if stype == 'monthly':
        dom = max(1, min(28, int(job.get('day_of_month') or 1)))
        ny, nm = (now_sh.year + 1, 1) if now_sh.month == 12 else (now_sh.year, now_sh.month + 1)
        last_day = calendar.monthrange(ny, nm)[1]
        return dt.datetime(ny, nm, min(dom, last_day), hour, minute, tzinfo=SHANGHAI).isoformat()

    if stype == 'weekly':
        next_dt = scheduled + dt.timedelta(days=7)
        return next_dt.isoformat()

    next_dt = scheduled + dt.timedelta(days=1)
    return next_dt.isoformat()


def evaluate_due(job: dict, now_sh: dt.datetime | None = None) -> tuple[bool, str, str]:
    """检查计划当前是否应当触发。返回 (is_due, trigger_mode, slot_key)。"""
    if not job.get('enabled'):
        return False, '', ''
    now_sh = now_sh or _now_shanghai()
    slot_key, scheduled = compute_current_slot(job, now_sh)
    if job.get('last_run_period') == slot_key:
        return False, '', slot_key
    if now_sh < scheduled:
        return False, '', slot_key

    # 仅针对“生效时间之后”的槽位自动补跑，避免新建/首次初始化当天意外补跑历史槽位
    guard_iso = job.get('updated_at') or job.get('created_at') or ''
    try:
        guard_dt = dt.datetime.fromisoformat(guard_iso).astimezone(SHANGHAI) if guard_iso else None
    except ValueError:
        guard_dt = None

    delay = (now_sh - scheduled).total_seconds()
    if delay <= 600:
        return True, 'scheduled', slot_key
    if job.get('catch_up_missed'):
        if guard_dt is None or scheduled >= guard_dt:
            return True, 'catch_up', slot_key
    return False, '', slot_key


@contextmanager
def _connect(db_path: Path | None = None):
    target = Path(db_path or DB_PATH)
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS scheduled_jobs (
                    id TEXT PRIMARY KEY,
                    preset_key TEXT NOT NULL DEFAULT '',
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    schedule_type TEXT NOT NULL DEFAULT 'monthly',
                    day_of_month INTEGER NOT NULL DEFAULT 1,
                    day_of_week INTEGER NOT NULL DEFAULT 1,
                    run_time TEXT NOT NULL DEFAULT '02:00',
                    period_mode TEXT NOT NULL DEFAULT 'previous_month',
                    city_mode TEXT NOT NULL DEFAULT 'all',
                    cities_json TEXT NOT NULL DEFAULT '[]',
                    datasets_json TEXT NOT NULL DEFAULT '[]',
                    followup_mode TEXT NOT NULL DEFAULT 'fulltime',
                    catch_up_missed INTEGER NOT NULL DEFAULT 1,
                    owner TEXT NOT NULL DEFAULT '',
                    last_run_period TEXT NOT NULL DEFAULT '',
                    last_run_at TEXT NOT NULL DEFAULT '',
                    last_run_id TEXT NOT NULL DEFAULT '',
                    last_status TEXT NOT NULL DEFAULT '',
                    last_message TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS schedule_runs (
                    id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    job_name TEXT NOT NULL,
                    trigger_mode TEXT NOT NULL,
                    target_period TEXT NOT NULL,
                    start_date TEXT NOT NULL,
                    end_date TEXT NOT NULL,
                    download_run_ids_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL,
                    message TEXT NOT NULL DEFAULT '',
                    triggered_at TEXT NOT NULL
                )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS historical_backups (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    city TEXT NOT NULL,
                    month TEXT NOT NULL,
                    dataset TEXT NOT NULL,
                    artifact_role TEXT NOT NULL DEFAULT '',
                    run_id TEXT NOT NULL,
                    file_id TEXT NOT NULL DEFAULT '',
                    file_path TEXT NOT NULL,
                    file_name TEXT NOT NULL,
                    start_date TEXT NOT NULL,
                    end_date TEXT NOT NULL,
                    sha256 TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'download',
                    created_at TEXT NOT NULL
                )"""
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_hist_backup_lookup ON historical_backups(city, month, dataset, created_at DESC)"
            )
            cols = {r['name'] for r in conn.execute("PRAGMA table_info(scheduled_jobs)").fetchall()}
            if 'followup_mode' not in cols:
                conn.execute("ALTER TABLE scheduled_jobs ADD COLUMN followup_mode TEXT NOT NULL DEFAULT 'fulltime'")
            yield conn
    finally:
        conn.close()


def _row_to_job(row: sqlite3.Row, now_sh: dt.datetime | None = None) -> dict:
    item = {
        'id': row['id'],
        'preset_key': row['preset_key'],
        'name': row['name'],
        'description': row['description'],
        'enabled': bool(row['enabled']),
        'schedule_type': row['schedule_type'],
        'day_of_month': int(row['day_of_month']),
        'day_of_week': int(row['day_of_week']),
        'run_time': row['run_time'],
        'period_mode': row['period_mode'],
        'city_mode': row['city_mode'],
        'cities': json.loads(row['cities_json'] or '[]'),
        'datasets': json.loads(row['datasets_json'] or '[]'),
        'followup_mode': (row['followup_mode'] if 'followup_mode' in row.keys() and row['followup_mode'] else 'fulltime'),
        'catch_up_missed': bool(row['catch_up_missed']),
        'owner': row['owner'],
        'last_run_period': row['last_run_period'],
        'last_run_at': row['last_run_at'],
        'last_run_id': row['last_run_id'],
        'last_status': row['last_status'],
        'last_message': row['last_message'],
        'created_at': row['created_at'],
        'updated_at': row['updated_at'],
    }
    item['next_run_at'] = compute_next_run_at(item, now_sh)
    return item


def _row_to_run(row: sqlite3.Row) -> dict:
    return {
        'id': row['id'],
        'job_id': row['job_id'],
        'job_name': row['job_name'],
        'trigger_mode': row['trigger_mode'],
        'target_period': row['target_period'],
        'start_date': row['start_date'],
        'end_date': row['end_date'],
        'download_run_ids': json.loads(row['download_run_ids_json'] or '[]'),
        'status': row['status'],
        'message': row['message'],
        'triggered_at': row['triggered_at'],
    }


def ensure_default_presets(db_path: Path | None = None) -> None:
    now_iso = _now_utc_iso()
    with _LOCK, _connect(db_path) as conn:
        existing_keys = {
            r['preset_key']
            for r in conn.execute("SELECT preset_key FROM scheduled_jobs WHERE preset_key != ''").fetchall()
        }
        count = conn.execute("SELECT COUNT(*) FROM scheduled_jobs").fetchone()[0]
        if count > 0 and existing_keys:
            return
        for preset in DEFAULT_PRESETS:
            if preset['preset_key'] in existing_keys:
                continue
            conn.execute(
                """INSERT INTO scheduled_jobs (
                    id, preset_key, name, description, enabled, schedule_type,
                    day_of_month, day_of_week, run_time, period_mode, city_mode,
                    cities_json, datasets_json, catch_up_missed, owner,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    uuid.uuid4().hex,
                    preset['preset_key'],
                    preset['name'],
                    preset['description'],
                    int(preset['enabled']),
                    preset['schedule_type'],
                    int(preset['day_of_month']),
                    int(preset['day_of_week']),
                    preset['run_time'],
                    preset['period_mode'],
                    preset['city_mode'],
                    json.dumps(preset['cities'], ensure_ascii=False),
                    json.dumps(preset['datasets'], ensure_ascii=False),
                    int(preset['catch_up_missed']),
                    '',
                    now_iso,
                    now_iso,
                ),
            )


def list_jobs(db_path: Path | None = None) -> list[dict]:
    ensure_default_presets(db_path)
    now_sh = _now_shanghai()
    with _LOCK, _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM scheduled_jobs ORDER BY CASE WHEN preset_key != '' THEN 0 ELSE 1 END, run_time, created_at"
        ).fetchall()
    return [_row_to_job(r, now_sh) for r in rows]


def get_job(job_id: str, db_path: Path | None = None) -> dict | None:
    ensure_default_presets(db_path)
    now_sh = _now_shanghai()
    with _LOCK, _connect(db_path) as conn:
        row = conn.execute("SELECT * FROM scheduled_jobs WHERE id = ?", (job_id,)).fetchone()
    return _row_to_job(row, now_sh) if row else None


def list_runs(limit: int = 30, db_path: Path | None = None) -> list[dict]:
    with _LOCK, _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM schedule_runs ORDER BY triggered_at DESC LIMIT ?",
            (max(1, min(200, int(limit))),),
        ).fetchall()
    return [_row_to_run(r) for r in rows]


def _validate_job_payload(payload: dict) -> dict:
    name = str(payload.get('name') or '').strip()
    if not name or len(name) > 60:
        raise ValueError('计划名称必填且不超过 60 字')
    description = str(payload.get('description') or '').strip()[:240]
    schedule_type = str(payload.get('schedule_type') or 'monthly').strip()
    if schedule_type not in ('monthly', 'weekly', 'daily'):
        raise ValueError('执行频率仅支持 monthly / weekly / daily')
    day_of_month = int(payload.get('day_of_month') or 1)
    if not (1 <= day_of_month <= 28):
        raise ValueError('每月执行日期需在 1 ~ 28 号之间')
    day_of_week = int(payload.get('day_of_week') or 1)
    if not (1 <= day_of_week <= 7):
        raise ValueError('每周执行日需在 1(周一) ~ 7(周日) 之间')
    run_time = str(payload.get('run_time') or '02:00').strip()
    hour, minute = _parse_hhmm(run_time)
    run_time = f'{hour:02d}:{minute:02d}'
    period_mode = str(payload.get('period_mode') or 'previous_month').strip()
    if period_mode not in ('previous_month', 'current_month', 'yesterday'):
        raise ValueError('业务账期口径仅支持 previous_month / current_month / yesterday')
    city_mode = str(payload.get('city_mode') or 'all').strip()
    if city_mode not in ('all', 'custom'):
        raise ValueError('城市范围仅支持 all / custom')
    cities = [str(c).strip().removesuffix('市') for c in (payload.get('cities') or []) if str(c).strip()]
    cities = list(dict.fromkeys(cities))
    if city_mode == 'custom' and not cities:
        raise ValueError('自定义城市范围需至少选择 1 个城市')
    datasets = [str(d).strip() for d in (payload.get('datasets') or []) if str(d).strip()]
    datasets = list(dict.fromkeys(datasets))
    if not datasets:
        raise ValueError('请至少选择 1 项需要定时采集的资料')
    from abnormal_followup import normalize_followup_mode
    followup_mode = normalize_followup_mode(payload.get('followup_mode'))
    return {
        'name': name,
        'description': description,
        'enabled': bool(payload.get('enabled', True)),
        'schedule_type': schedule_type,
        'day_of_month': day_of_month,
        'day_of_week': day_of_week,
        'run_time': run_time,
        'period_mode': period_mode,
        'city_mode': city_mode,
        'cities': cities,
        'datasets': datasets,
        'followup_mode': followup_mode,
        'catch_up_missed': bool(payload.get('catch_up_missed', True)),
    }


def create_job(payload: dict, owner: str = '', db_path: Path | None = None) -> dict:
    ensure_default_presets(db_path)
    clean = _validate_job_payload(payload)
    now_iso = _now_utc_iso()
    job_id = uuid.uuid4().hex
    with _LOCK, _connect(db_path) as conn:
        conn.execute(
            """INSERT INTO scheduled_jobs (
                id, preset_key, name, description, enabled, schedule_type,
                day_of_month, day_of_week, run_time, period_mode, city_mode,
                cities_json, datasets_json, followup_mode, catch_up_missed, owner,
                created_at, updated_at
            ) VALUES (?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                job_id,
                clean['name'],
                clean['description'],
                int(clean['enabled']),
                clean['schedule_type'],
                clean['day_of_month'],
                clean['day_of_week'],
                clean['run_time'],
                clean['period_mode'],
                clean['city_mode'],
                json.dumps(clean['cities'], ensure_ascii=False),
                json.dumps(clean['datasets'], ensure_ascii=False),
                clean['followup_mode'],
                int(clean['catch_up_missed']),
                owner,
                now_iso,
                now_iso,
            ),
        )
    return get_job(job_id, db_path)


def update_job(job_id: str, payload: dict, owner: str = '', db_path: Path | None = None) -> dict:
    existing = get_job(job_id, db_path)
    if not existing:
        raise KeyError('定时任务不存在')
    merged = {**existing, **payload}
    clean = _validate_job_payload(merged)
    now_iso = _now_utc_iso()
    with _LOCK, _connect(db_path) as conn:
        conn.execute(
            """UPDATE scheduled_jobs SET
                name = ?, description = ?, enabled = ?, schedule_type = ?,
                day_of_month = ?, day_of_week = ?, run_time = ?, period_mode = ?,
                city_mode = ?, cities_json = ?, datasets_json = ?,
                followup_mode = ?, catch_up_missed = ?, owner = COALESCE(NULLIF(?, ''), owner),
                updated_at = ?
            WHERE id = ?""",
            (
                clean['name'],
                clean['description'],
                int(clean['enabled']),
                clean['schedule_type'],
                clean['day_of_month'],
                clean['day_of_week'],
                clean['run_time'],
                clean['period_mode'],
                clean['city_mode'],
                json.dumps(clean['cities'], ensure_ascii=False),
                json.dumps(clean['datasets'], ensure_ascii=False),
                clean['followup_mode'],
                int(clean['catch_up_missed']),
                owner,
                now_iso,
                job_id,
            ),
        )
    return get_job(job_id, db_path)


def delete_job(job_id: str, db_path: Path | None = None) -> bool:
    with _LOCK, _connect(db_path) as conn:
        cur = conn.execute("DELETE FROM scheduled_jobs WHERE id = ?", (job_id,))
        return cur.rowcount > 0


# ────────────────────── 历史月度备份索引（供兼职核算自动复用） ──────────────────────

def record_historical_backups(
    run_id: str,
    run_root: Path,
    files: list[dict],
    *,
    source: str = 'download',
    db_path: Path | None = None,
) -> int:
    """将成功发布的城市月度成品登记到本地历史备份索引。"""
    if not files:
        return 0
    now_iso = _now_utc_iso()
    inserted = 0
    rows = []
    for entry in files:
        if entry.get('record_hidden'):
            continue
        role = str(entry.get('artifact_role') or '')
        if role == 'summary':
            continue
        dataset = str(entry.get('dataset') or '').strip()
        city = str(entry.get('city') or '').strip().removesuffix('市')
        if not dataset or not city or city in ('全部城市', '多城市', '多城市汇总', '汇总'):
            continue
        rel = entry.get('relative_path')
        if not rel:
            continue
        abs_path = (Path(run_root) / rel).resolve()
        if not abs_path.is_file():
            continue
        start_s = str(entry.get('start') or '')[:10]
        end_s = str(entry.get('end') or '')[:10]
        month = start_s[:7] if len(start_s) >= 7 and start_s[4] == '-' else now_iso[:7]
        rows.append((
            city,
            month,
            dataset,
            role,
            str(run_id),
            str(entry.get('id') or ''),
            str(abs_path),
            str(entry.get('name') or abs_path.name),
            start_s,
            end_s,
            str(entry.get('sha256') or ''),
            source,
            now_iso,
        ))
    if not rows:
        return 0
    with _LOCK, _connect(db_path) as conn:
        conn.executemany(
            """INSERT INTO historical_backups (
                city, month, dataset, artifact_role, run_id, file_id,
                file_path, file_name, start_date, end_date, sha256, source, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            rows,
        )
        inserted = len(rows)
    return inserted


def find_historical_backup(
    city: str,
    month: str,
    dataset: str,
    *,
    start_date: str = '',
    end_date: str = '',
    db_path: Path | None = None,
) -> list[dict]:
    """按 (城市, 月份, 资料类型) 查找可用的最新本地历史备份文件。

    对 problem（问题单）可能同时返回 problem_summary 与 problem_detail 两份文件。
    """
    norm_city = str(city or '').strip().removesuffix('市')
    norm_month = str(month or '').strip()[:7]
    if not norm_city or not norm_month or not dataset:
        return []
    with _LOCK, _connect(db_path) as conn:
        rows = conn.execute(
            """SELECT * FROM historical_backups
               WHERE city = ? AND month = ? AND dataset = ?
               ORDER BY created_at DESC LIMIT 30""",
            (norm_city, norm_month, dataset),
        ).fetchall()
    if not rows:
        return []
    # 优先选覆盖整月（或覆盖请求区间）且磁盘文件实际存在的最新一次 run_id
    by_run: dict[str, list[dict]] = {}
    run_order: list[str] = []
    for r in rows:
        fp = Path(r['file_path'])
        if not fp.is_file():
            continue
        rid = r['run_id']
        if rid not in by_run:
            by_run[rid] = []
            run_order.append(rid)
        by_run[rid].append(dict(r))

    for rid in run_order:
        items = by_run[rid]
        if start_date and end_date:
            s0 = items[0].get('start_date') or ''
            e0 = items[0].get('end_date') or ''
            if s0 and e0 and s0 <= start_date and e0 >= end_date:
                return items
    return by_run[run_order[0]] if run_order else []


def summarize_backups(db_path: Path | None = None) -> list[dict]:
    """汇总按月份统计的本地历史备份概览，供定时任务页面展示。"""
    with _LOCK, _connect(db_path) as conn:
        rows = conn.execute(
            """SELECT month,
                      COUNT(DISTINCT city) AS city_count,
                      COUNT(DISTINCT dataset) AS dataset_count,
                      COUNT(*) AS file_count,
                      MAX(created_at) AS latest_at
               FROM historical_backups
               GROUP BY month
               ORDER BY month DESC
               LIMIT 18"""
        ).fetchall()
    return [dict(r) for r in rows]


# ────────────────────── 计划触发与执行 ──────────────────────

def _default_admin_owner() -> str:
    try:
        from download_accounts import list_accounts
        accounts = list_accounts()
        for acc in accounts:
            if acc.get('role') == 'admin' and acc.get('enabled', True):
                return acc.get('owner') or acc.get('id') or 'admin'
        if accounts:
            return accounts[0].get('owner') or accounts[0].get('id') or 'admin'
    except Exception:
        pass
    return 'admin'


def _resolve_cities_for_group(group: str, job: dict) -> list[str]:
    if job.get('city_mode') == 'custom' and job.get('cities'):
        return list(job['cities'])
    if group == 'lanorange_mdr':
        try:
            import lanorange_mdr_directory as mdr_dir
            data = mdr_dir.load()
            names = [mdr_dir.normalize_name(c.get('name')) for c in data.get('cities') or [] if c.get('name')]
            names = list(dict.fromkeys(n for n in names if n))
            if names:
                return names
        except Exception:
            pass
        from lanorange_mdr_catalog import SELECTABLE_CITIES
        return sorted(SELECTABLE_CITIES)
    if group in ('payout', 'xiaoxiang', 'mdr_global'):
        return ['全部城市']
    import fengshen_city_catalog as city_catalog
    return list(city_catalog.selectable_cities())


def _partition_datasets(datasets: list[str]) -> list[tuple[str, list[str]]]:
    """把所选资料按平台兼容组拆分，保证每组都能通过 download_service.validate_request。"""
    from lanorange_mdr_catalog import DATASETS as MDR_DATASETS
    from download_service import BAIZE_DATASET, XIAOXIANG_SELECTION

    groups: dict[str, list[str]] = {}
    for ds in datasets:
        if ds in MDR_DATASETS:
            key = 'lanorange_mdr'
        elif ds == BAIZE_DATASET:
            key = 'payout_' + ds
        elif ds in XIAOXIANG_SELECTION:
            key = 'xiaoxiang'
        elif ds == 'abnormal_riders':
            key = 'mdr_global'
        else:
            # 风神 + 业务报表（problem/payment_binding/abnormal_followup）可直接同批提交
            key = 'fengshen_core'
        groups.setdefault(key, []).append(ds)
    return list(groups.items())


def _try_silent_auth_refresh(datasets: list[str]) -> None:
    """触发前静默续期有本地加密凭据的平台（新蓝橙 / 商翼），降低无人值守失败率。"""
    try:
        from binding_source_auth import get_manager, CREDENTIAL_SOURCES
        mgr = get_manager()
        for src in CREDENTIAL_SOURCES:
            try:
                st = mgr.status(src)
                if st.get('credential_saved') and not st.get('authenticated'):
                    mgr.recover(src)
            except Exception:
                continue
    except Exception:
        pass


def trigger_job(
    job_id: str,
    *,
    trigger_mode: str = 'manual',
    override_month: str | None = None,
    slot_key: str | None = None,
    actor_owner: str = '',
    db_path: Path | None = None,
) -> dict:
    """立即执行或按调度槽位执行一条定时计划，返回执行记录。"""
    job = get_job(job_id, db_path)
    if not job:
        raise KeyError('定时任务不存在')
    now_sh = _now_shanghai()
    now_iso = _now_utc_iso()
    target_period, start_iso, end_iso = compute_target_period(
        job['period_mode'], now_sh, override_month=override_month
    )
    effective_slot = slot_key or (compute_current_slot(job, now_sh)[0] if trigger_mode != 'manual' else '')

    _try_silent_auth_refresh(job['datasets'])

    owner = actor_owner or job.get('owner') or _default_admin_owner()
    run_ids: list[str] = []
    errors: list[str] = []

    try:
        from download_jobs import get_manager
        from download_service import validate_request
        manager = get_manager()
        for group_key, ds_list in _partition_datasets(job['datasets']):
            cities = _resolve_cities_for_group(group_key, job)
            payload = {
                'cities': cities,
                'datasets': ds_list,
                'start': start_iso,
                'end': end_iso,
                'task_kind': 'download',
            }
            if len(target_period) == 7 and target_period[4] == '-':
                payload['lanorange_months'] = [target_period]
            if 'abnormal_followup' in ds_list and job.get('followup_mode') == 'parttime':
                payload['followup_mode'] = 'parttime'
            if any(d in ('payment_binding', 'abnormal_followup', 'abnormal_riders') for d in ds_list) and all(
                d in ('payment_binding', 'abnormal_followup', 'abnormal_riders') for d in ds_list
            ):
                payload['task_kind'] = 'generate'
            try:
                config = validate_request(payload)
                config['scheduled_job_id'] = job['id']
                config['scheduled_job_name'] = job['name']
                config['scheduled_backup'] = True
                config['scheduled_period'] = target_period
                req_id = f"sched_{job['id'][:8]}_{effective_slot or uuid.uuid4().hex[:8]}_{group_key}"
                created = manager.create(owner, config, request_id=req_id)
                run_ids.append(created['id'])
            except Exception as exc:
                errors.append(f'{group_key}: {exc}')
    except Exception as exc:
        errors.append(str(exc))

    status = 'queued' if run_ids and not errors else ('partial' if run_ids else 'error')
    if run_ids and not errors:
        message = f'已提交 {len(run_ids)} 个下载任务（账期 {start_iso} 至 {end_iso}）'
    elif run_ids:
        message = f'已提交 {len(run_ids)} 个任务，部分分组异常：{"；".join(errors)}'
    else:
        message = f'触发失败：{"；".join(errors) or "未知错误"}'

    record_id = uuid.uuid4().hex
    with _LOCK, _connect(db_path) as conn:
        conn.execute(
            """INSERT INTO schedule_runs (
                id, job_id, job_name, trigger_mode, target_period,
                start_date, end_date, download_run_ids_json, status, message, triggered_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                record_id,
                job['id'],
                job['name'],
                trigger_mode,
                target_period,
                start_iso,
                end_iso,
                json.dumps(run_ids, ensure_ascii=False),
                status,
                message,
                now_iso,
            ),
        )
        conn.execute(
            """UPDATE scheduled_jobs SET
                last_run_period = CASE WHEN ? != '' THEN ? ELSE last_run_period END,
                last_run_at = ?,
                last_run_id = ?,
                last_status = ?,
                last_message = ?
            WHERE id = ?""",
            (
                effective_slot,
                effective_slot,
                now_iso,
                run_ids[0] if run_ids else '',
                status,
                message,
                job['id'],
            ),
        )
    return {
        'id': record_id,
        'job_id': job['id'],
        'job_name': job['name'],
        'trigger_mode': trigger_mode,
        'target_period': target_period,
        'start_date': start_iso,
        'end_date': end_iso,
        'download_run_ids': run_ids,
        'status': status,
        'message': message,
        'triggered_at': now_iso,
    }


def tick_once(now_sh: dt.datetime | None = None, db_path: Path | None = None) -> list[dict]:
    """巡检一次所有已启用计划；到期或漏跑则按序触发。"""
    now_sh = now_sh or _now_shanghai()
    triggered = []
    for job in list_jobs(db_path):
        due, mode, slot_key = evaluate_due(job, now_sh)
        if due:
            triggered.append(trigger_job(job['id'], trigger_mode=mode, slot_key=slot_key, db_path=db_path))
    return triggered


def start_scheduler() -> None:
    global _SCHEDULER_THREAD
    with _LOCK:
        if _SCHEDULER_THREAD is not None and _SCHEDULER_THREAD.is_alive():
            return
        ensure_default_presets()
        _STOP_EVENT.clear()

        def _loop():
            # 启动后稍等 8 秒，让主服务和城市缓存先初始化完成再检测漏跑
            if _STOP_EVENT.wait(8):
                return
            while not _STOP_EVENT.is_set():
                try:
                    tick_once()
                except Exception:
                    pass
                _STOP_EVENT.wait(_CHECK_INTERVAL_SECONDS)

        _SCHEDULER_THREAD = threading.Thread(target=_loop, name='scheduled-downloads', daemon=True)
        _SCHEDULER_THREAD.start()


def stop_scheduler() -> None:
    _STOP_EVENT.set()


# ────────────────────── FastAPI 路由 ──────────────────────

@router.get('')
def api_list_schedules(request: Request):
    from download_accounts import require_account
    user = require_account(request)
    return {
        'can_manage': user.get('role') == 'admin',
        'jobs': list_jobs(),
        'runs': list_runs(limit=30),
        'backups': summarize_backups(),
        'dataset_groups': SCHEDULABLE_DATASET_GROUPS,
        'timezone': 'Asia/Shanghai',
        'server_time': _now_shanghai().isoformat(),
    }


@router.post('')
async def api_create_schedule(request: Request):
    from download_accounts import require_admin
    admin = require_admin(request)
    body = await request.json()
    try:
        job = create_job(body, owner=admin.get('owner') or '')
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {'job': job}


@router.put('/{job_id}')
async def api_update_schedule(job_id: str, request: Request):
    from download_accounts import require_admin
    admin = require_admin(request)
    body = await request.json()
    try:
        job = update_job(job_id, body, owner=admin.get('owner') or '')
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {'job': job}


@router.post('/{job_id}/toggle')
async def api_toggle_schedule(job_id: str, request: Request):
    from download_accounts import require_admin
    admin = require_admin(request)
    existing = get_job(job_id)
    if not existing:
        raise HTTPException(404, '定时任务不存在')
    body = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    next_enabled = bool(body['enabled']) if 'enabled' in body else not existing['enabled']
    job = update_job(job_id, {'enabled': next_enabled}, owner=admin.get('owner') or '')
    return {'job': job}


@router.delete('/{job_id}')
def api_delete_schedule(job_id: str, request: Request):
    from download_accounts import require_admin
    require_admin(request)
    if not delete_job(job_id):
        raise HTTPException(404, '定时任务不存在')
    return {'deleted': True}


@router.post('/{job_id}/run')
async def api_run_schedule_now(job_id: str, request: Request):
    from download_accounts import require_admin
    admin = require_admin(request)
    body = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    override_month = str(body.get('month') or '').strip() or None
    try:
        record = trigger_job(
            job_id,
            trigger_mode='manual',
            override_month=override_month,
            actor_owner=admin.get('owner') or '',
        )
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {'run': record, 'job': get_job(job_id)}
