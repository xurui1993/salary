"""Independent queue and automatic material acquisition orchestrator for full-time payroll."""
from __future__ import annotations

import calendar
from contextlib import contextmanager
import datetime as dt
import json
from pathlib import Path
import queue
import sqlite3
import threading
import time
from typing import Any
import uuid

from delivery_store import DeliveryStore, project_store
from download_archive import archive_component
from download_concurrency import is_rate_limit_or_transient
from fulltime_audit_backup import (
    export_cleaned_waybills_csv,
    generate_monthly_audit_backups,
    generate_monthly_audit_backups_isolated,
    rebuild_problem_deliverables_from_prepared,
)
from fulltime_plan_store import load_salary_plan
from fulltime_processor import run_fulltime_calculation, run_fulltime_calculation_isolated
from payroll_fast_sheets import process_pool_allowed

_ORIG_RUN_FULLTIME_CALC = run_fulltime_calculation
_ORIG_AUDIT_BACKUP = generate_monthly_audit_backups
_REMOVED_DOWNLOAD_DATASETS = frozenset({"material_rental"})
from fulltime_template_spec import inspect_fulltime_template
from parttime_source import ROOT, SourceError
from template_library import fulltime_template_path

_QUEUE_SINGLETON: "FulltimePayrollQueue | None" = None
_QUEUE_LOCK = threading.Lock()

DATASET_LABELS_CN: dict[str, str] = {
    "rider_monthly": "风神账单",
    "delivery_fee": "配送费",
    "fraud": "欺诈单",
    "delivery_waybill": "运单数据（全城送）",
    "penalty": "违规扣款",
    "problem": "问题单",
    "rider_detail": "当月骑手详情",
    "rider_detail_prev": "上月骑手详情",
    "rider_detail_next": "次月骑手详情",
    "attendance_detail": "骑手出勤",
    "payment_binding": "骑手支付绑定",
    "invitation_records": "线上拉新",
    "material_rental": "物资租用登记",
    "lcmdr_archive": "蓝橙骑手档案",
    "lcmdr_exit": "蓝橙骑手离职",
    "lcmdr_batch_exit": "蓝橙批量离职",
    "lcmdr_exit_report": "蓝橙离职报备",
    "lcmdr_part_price": "蓝橙兼职价格档案",
    "lcmdr_leave": "蓝橙骑手请假",
    "lcmdr_type_change": "蓝橙兼全职变更",
    # 兼容历史任务展示
    "lcmdr_rider_archive": "蓝橙骑手档案",
    "lcmdr_resign_leave": "蓝橙离职请假",
    "lcmdr_employment_change": "蓝橙兼全职变更",
}


_NOISY_SUB_LOG_PATTERNS = (
    "下载任务已排队",
    "开始执行下载任务",
    "下载任务已完成",
    "下载任务部分完成",
    "[汇总] 各城市成品已提交",
    "[账单] 运单完成日期和全城市范围已核对",
    "[下载] 正在获取本批",
    "[资料] 正在通过接口采集运单第",
    "[分批] 周期",
    "[导出] 出勤明细第",
    "[下载] 领取出勤明细第",
    "[完成] 已合并",
    "[下载] 新蓝橙",
    "[完成] 新蓝橙",
    "取分离站点过滤（排除）",
    "站点口径过滤（排除取分离）",
    "[格式化]",
    "成品生成完成",
)


def _should_forward_sub_log(txt: str, level: str) -> bool:
    """Filter repetitive low-level download chatter; always keep warnings/errors and business milestones."""
    if level in ("WARN", "WARNING", "ERROR", "SUCCESS"):
        return True
    if any(pat in txt for pat in _NOISY_SUB_LOG_PATTERNS):
        return False
    return True


def _init_materials(required: list[str], skip_payment_binding: bool) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for ds in required:
        if ds in _REMOVED_DOWNLOAD_DATASETS:
            continue
        skipped = ds == "payment_binding" and skip_payment_binding
        items.append({
            "key": ds,
            "label": DATASET_LABELS_CN.get(ds, ds),
            "status": "skipped" if skipped else "pending",
            "elapsed_seconds": None,
            "detail": "已按选项跳过" if skipped else "等待开始",
            "filename": "",
        })
    return items


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _month_date_range(month: str) -> tuple[str, str]:
    parts = str(month or "").strip().split("-")
    if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
        raise SourceError("结算月份格式无效，应为 YYYY-MM（例如 2026-11）")
    year, mon = int(parts[0]), int(parts[1])
    if mon < 1 or mon > 12:
        raise SourceError("结算月份超出有效范围")
    last_day = calendar.monthrange(year, mon)[1]
    start = f"{year:04d}-{mon:02d}-01"
    end = f"{year:04d}-{mon:02d}-{last_day:02d}"
    return start, end


def _prev_month_date_range(month: str) -> tuple[str, str]:
    year, mon = map(int, month.split("-"))
    py, pm = (year - 1, 12) if mon == 1 else (year, mon - 1)
    last_day = calendar.monthrange(py, pm)[1]
    return f"{py:04d}-{pm:02d}-01", f"{py:04d}-{pm:02d}-{last_day:02d}"


def _next_month_date_range(month: str) -> tuple[str, str]:
    year, mon = map(int, month.split("-"))
    ny, nm = (year + 1, 1) if mon == 12 else (year, mon + 1)
    start = f"{ny:04d}-{nm:02d}-01"
    today = dt.date.today()
    yesterday = today - dt.timedelta(days=1)
    last_day = dt.date(ny, nm, calendar.monthrange(ny, nm)[1])
    end_date = min(yesterday, last_day)
    if end_date < dt.date(ny, nm, 1):
        end_date = dt.date(ny, nm, 1)
    return start, end_date.isoformat()


def fulltime_category_dir(city: str, month: str, store: DeliveryStore | None = None, project_name: str = "淘宝闪购") -> Path:
    active_store = store or project_store()
    return (
        active_store.root
        / "全职核算"
        / archive_component(project_name)
        / archive_component(city)
        / archive_component(month)
    )


class FulltimePayrollQueue:
    def __init__(self, root: str | Path = ROOT, autostart: bool = True):
        self.root = Path(root).resolve()
        self.db_path = self.root / "backend/.local_downloads/fulltime_queue.sqlite3"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.closing = threading.Event()
        self.thread: threading.Thread | None = None
        self._calc_thread: threading.Thread | None = None
        self._calc_queue: queue.Queue[tuple[dict[str, Any], dict[str, list[Path]], float] | None] = queue.Queue(maxsize=1)
        self._stop_flags: dict[str, threading.Event] = {}
        self._active_runs: dict[str, set[tuple[str, str]]] = {}
        # Read by runtime_diagnostics heartbeat to report the running task stage.
        self.current_task: dict[str, Any] | None = None

        with self._conn() as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS fulltime_tasks(
                    id TEXT PRIMARY KEY,
                    wid TEXT NOT NULL,
                    owner TEXT NOT NULL,
                    status TEXT NOT NULL,
                    hidden INTEGER NOT NULL DEFAULT 0,
                    created REAL NOT NULL,
                    body TEXT NOT NULL
                )"""
            )
            cols = {r[1] for r in db.execute("PRAGMA table_info(fulltime_tasks)").fetchall()}
            if "hidden" not in cols:
                db.execute("ALTER TABLE fulltime_tasks ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0")
            # 服务重启时，未完成的进行中任务标记为已中断
            rows = db.execute(
                "SELECT id, body FROM fulltime_tasks WHERE status IN ('preparing','calculating')"
            ).fetchall()
            for row in rows:
                task = json.loads(row["body"])
                task["status"] = "interrupted"
                task["current_action"] = "服务曾重启，任务已中断；可点击重试继续"
                task["finished_at"] = _now_iso()
                db.execute(
                    "UPDATE fulltime_tasks SET status=?, body=? WHERE id=?",
                    ("interrupted", json.dumps(task, ensure_ascii=False), row["id"]),
                )

        if autostart:
            self._calc_thread = threading.Thread(target=self._calc_worker_loop, name="fulltime-payroll-calc", daemon=True)
            self._calc_thread.start()
            self.thread = threading.Thread(target=self._worker_loop, name="fulltime-payroll-worker", daemon=True)
            self.thread.start()

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=20)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _save(self, task: dict[str, Any]) -> None:
        with self.lock, self._conn() as db:
            db.execute(
                "INSERT OR REPLACE INTO fulltime_tasks(id, wid, owner, status, hidden, created, body) VALUES (?,?,?,?,?,?,?)",
                (
                    task["id"],
                    task["wid"],
                    task["owner"],
                    task["status"],
                    1 if task.get("hidden") else 0,
                    float(task.get("created_ts", time.time())),
                    json.dumps(task, ensure_ascii=False),
                ),
            )

    def _append_log(self, task: dict[str, Any], message: str, level: str = "INFO") -> None:
        logs = task.setdefault("logs", [])
        now_s = dt.datetime.now().strftime("%H:%M:%S")
        clean_msg = str(message or "").strip()
        if not clean_msg:
            return
        if logs:
            prev = logs[-1]
            if prev.get("level") == level and prev.get("text") == clean_msg:
                prev["time"] = now_s
                prev["count"] = int(prev.get("count") or 1) + 1
                self._save(task)
                return
            # 防止多线程并行采集时相同 INFO 里程碑交错重复刷屏
            if level == "INFO":
                for existing in reversed(logs[-60:]):
                    if existing.get("level") == "INFO" and existing.get("text") == clean_msg:
                        existing["time"] = now_s
                        existing["count"] = int(existing.get("count") or 1) + 1
                        self._save(task)
                        return
        logs.append({
            "time": now_s,
            "level": level,
            "text": clean_msg,
        })
        if len(logs) > 300:
            del logs[:-300]
        self._save(task)

    def submit(
        self,
        *,
        wid: str,
        owner: str,
        cities: list[str],
        month: str,
        exclude_separation: bool = True,
        skip_payment_binding: bool = False,
        use_cache: bool = False,
    ) -> list[dict[str, Any]]:
        clean_cities = []
        for c in cities:
            name = str(c or "").strip()
            if name and name not in clean_cities:
                clean_cities.append(name)
        if not clean_cities:
            raise SourceError("请至少选择一个城市")
        start, end = _month_date_range(month)

        created_tasks: list[dict[str, Any]] = []
        for city in clean_cities:
            tpl_path = fulltime_template_path(self.root, city)
            spec = inspect_fulltime_template(tpl_path, city=city)
            # 全部城市均拉取整月「骑手考勤」（查账备份）+ 蓝橙全量离职/价格档案 + 上月骑手详情（发薪名单判定 & N-3 异常核验）
            required_ds = [ds for ds in spec.required_datasets if ds not in _REMOVED_DOWNLOAD_DATASETS]
            for extra_ds in (
                "attendance_detail",
                "lcmdr_batch_exit",
                "lcmdr_exit_report",
                "lcmdr_part_price",
                "rider_detail_prev",
            ):
                if extra_ds not in required_ds:
                    required_ds.append(extra_ds)
            task_id = f"ft_{uuid.uuid4().hex[:16]}"
            now_ts = time.time()
            task = {
                "id": task_id,
                "wid": wid,
                "owner": owner,
                "project": "淘宝闪购",
                "city": city,
                "month": month,
                "start": start,
                "end": end,
                "template": tpl_path.name,
                "uses_all_city_send": spec.uses_all_city_send,
                "required_datasets": required_ds,
                "exclude_separation": bool(exclude_separation),
                "skip_payment_binding": bool(skip_payment_binding),
                "use_cache": bool(use_cache),
                "materials": _init_materials(required_ds, bool(skip_payment_binding)),
                "timing": {"download_seconds": None, "calc_seconds": None, "total_seconds": None},
                "warnings": [],
                "problem_exclude_history": [],
                "live_refresh_history": [],
                "live_refresh_runs": [],
                "salary_plan_info": None,
                "roster_export_file": "",
                "roster_export_filename": "",
                "hidden": False,
                "status": "queued",
                "progress": 0,
                "current_action": "已入队，等待开始全职核算",
                "created_ts": now_ts,
                "created_at": _now_iso(),
                "finished_at": None,
                "stats": None,
                "output_dir": "",
                "output_file": "",
                "output_filename": "",
                "logs": [],
            }
            self._save(task)
            created_tasks.append(task)

        self.wake.set()
        return created_tasks

    def list_tasks(self, wid: str, owner: str | None = None, hidden: bool = False) -> tuple[list[dict[str, Any]], int]:
        h_val = 1 if hidden else 0
        with self.lock, self._conn() as db:
            if owner:
                rows = db.execute(
                    "SELECT body FROM fulltime_tasks WHERE wid=? AND owner=? AND hidden=? ORDER BY created DESC",
                    (wid, owner, h_val),
                ).fetchall()
                cnt_row = db.execute(
                    "SELECT COUNT(*) FROM fulltime_tasks WHERE wid=? AND owner=? AND hidden=1",
                    (wid, owner),
                ).fetchone()
            else:
                rows = db.execute(
                    "SELECT body FROM fulltime_tasks WHERE wid=? AND hidden=? ORDER BY created DESC",
                    (wid, h_val),
                ).fetchall()
                cnt_row = db.execute(
                    "SELECT COUNT(*) FROM fulltime_tasks WHERE wid=? AND hidden=1",
                    (wid,),
                ).fetchone()
        return [json.loads(r["body"]) for r in rows], int(cnt_row[0] if cnt_row else 0)

    def set_visibility(self, wid: str, ids: list[str], restore: bool = False) -> int:
        updated = 0
        for tid in ids:
            try:
                task = self.get_task(wid, tid)
            except SourceError:
                continue
            if not restore and task["status"] in ("preparing", "calculating"):
                continue
            task["hidden"] = not restore
            self._save(task)
            updated += 1
        return updated

    def delete_tasks(self, wid: str, ids: list[str], delete_files: bool = True) -> list[str]:
        deleted: list[str] = []
        store = project_store()
        for tid in ids:
            try:
                task = self.get_task(wid, tid)
            except SourceError:
                continue
            if task["status"] in ("preparing", "calculating"):
                continue
            store.purge(f"fulltime:{wid}:{tid}", delete_files=delete_files)
            with self.lock, self._conn() as db:
                db.execute("DELETE FROM fulltime_tasks WHERE wid=? AND id=?", (wid, tid))
            deleted.append(tid)
        return deleted

    def get_task(self, wid: str, task_id: str) -> dict[str, Any]:
        with self.lock, self._conn() as db:
            row = db.execute(
                "SELECT body FROM fulltime_tasks WHERE wid=? AND id=?",
                (wid, task_id),
            ).fetchone()
        if not row:
            raise SourceError("未找到对应的全职核算任务")
        return json.loads(row["body"])

    def stop_task(self, wid: str, task_id: str) -> dict[str, Any]:
        task = self.get_task(wid, task_id)
        if task["status"] not in ("queued", "preparing", "calculating"):
            return task
        ev = self._stop_flags.setdefault(task_id, threading.Event())
        ev.set()
        with self.lock:
            active_set = list(self._active_runs.get(task_id) or ())
        for active_owner, active_run_id in active_set:
            try:
                from download_jobs import get_manager
                get_manager().cancel(active_owner, active_run_id)
            except Exception:
                pass
        task["status"] = "interrupted"
        task["current_action"] = "已手动暂停/停止，可随时重试"
        task["finished_at"] = _now_iso()
        self._append_log(task, "任务已手动暂停/停止", "WARN")
        return task

    @staticmethod
    def _existing_ready_paths(material: dict[str, Any]) -> list[Path]:
        if material.get("status") != "ready":
            return []
        raw_paths = material.get("file_paths") or []
        if not isinstance(raw_paths, list) or not raw_paths:
            return []
        paths = [Path(p) for p in raw_paths if isinstance(p, str) and p.strip()]
        if paths and all(p.is_file() for p in paths):
            return paths
        return []

    def retry_task(self, wid: str, task_id: str) -> dict[str, Any]:
        task = self.get_task(wid, task_id)
        if task["status"] in ("preparing", "calculating"):
            raise SourceError("任务正在执行中，无需重试")
        self._stop_flags.pop(task_id, None)
        task["status"] = "queued"
        task["progress"] = 0
        task["current_action"] = "已重新入队，等待执行"
        task["finished_at"] = None
        old_by_key = {
            str(m.get("key") or ""): m
            for m in (task.get("materials") or [])
            if isinstance(m, dict)
        }
        fresh_mats = _init_materials(
            list(task.get("required_datasets") or []),
            bool(task.get("skip_payment_binding", False)),
        )
        use_cache = bool(task.get("use_cache", False))
        reused_count = 0
        if use_cache:
            for item in fresh_mats:
                key = item["key"]
                if item["status"] == "skipped":
                    continue
                prev = old_by_key.get(key)
                if prev and self._existing_ready_paths(prev):
                    item.update({
                        "status": "ready",
                        "elapsed_seconds": prev.get("elapsed_seconds"),
                        "filename": prev.get("filename", ""),
                        "detail": f"复用已就绪资料（{len(prev.get('file_paths') or [])} 个文件）",
                        "run_id": prev.get("run_id", ""),
                        "file_id": prev.get("file_id", ""),
                        "file_paths": list(prev.get("file_paths") or []),
                    })
                    reused_count += 1
        task["materials"] = fresh_mats
        if reused_count > 0:
            task["current_action"] = f"已重新入队（将复用 {reused_count} 项已就绪资料，仅补拉缺失项）"
        task["timing"] = {"download_seconds": None, "calc_seconds": None, "total_seconds": None}
        task["warnings"] = []
        self._save(task)
        self.wake.set()
        return task

    def record_problem_exclude(self, wid: str, task_id: str, summary: str, detail_logs: list[dict[str, Any]]) -> dict[str, Any]:
        task = self.get_task(wid, task_id)
        history = task.setdefault("problem_exclude_history", [])
        history.insert(0, {
            "time": _now_iso(),
            "summary": summary,
            "logs": detail_logs[-30:],
        })
        if len(history) > 10:
            del history[10:]
        self._append_log(task, f"问题单剔除完成：{summary}", "SUCCESS")
        return task

    def record_salary_plan_import(self, wid: str, task_id: str, info: dict[str, Any]) -> dict[str, Any]:
        task = self.get_task(wid, task_id)
        task["salary_plan_info"] = {
            "time": _now_iso(),
            "filename": info.get("filename", ""),
            "filled_plan_rows": info.get("filled_plan_rows", 0),
            "filled_date_rows": info.get("filled_date_rows", 0),
            "matched_rows": info.get("matched_rows", 0),
            "total_rows": info.get("total_rows", 0),
        }
        self._append_log(
            task,
            f"已导入薪资方案与首跑日期（{info.get('filename', '')}）：回填方案 {info.get('filled_plan_rows', 0)} 条、首跑日期 {info.get('filled_date_rows', 0)} 条",
            "SUCCESS",
        )
        return task

    def record_live_refresh(self, wid: str, task_id: str, summary: dict[str, Any]) -> dict[str, Any]:
        task = self.get_task(wid, task_id)
        history = task.setdefault("live_refresh_history", [])
        history.insert(0, {
            "time": _now_iso(),
            "date_suffix": summary.get("date_suffix", ""),
            "targets": summary.get("targets", []),
            "summary": summary.get("summary", ""),
            "renamed_sheets": summary.get("renamed_sheets", {}),
            "abnormal_summary": summary.get("abnormal_summary"),
            "timing": summary.get("timing"),
        })
        if len(history) > 15:
            del history[15:]
        self._append_log(task, f"一键实时刷新完成：{summary.get('summary', '')}", "SUCCESS")
        return task

    def start_live_refresh_run(
        self,
        wid: str,
        task_id: str,
        targets: list[str],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        import uuid
        with self.lock:
            task = self.get_task(wid, task_id)
            runs = task.setdefault("live_refresh_runs", [])
            if any(r.get("status") == "running" for r in runs):
                raise SourceError("该批次已有实时刷新任务正在执行，请等待完成后再试")
            now_ts = time.time()
            run = {
                "id": f"lr_{uuid.uuid4().hex[:10]}",
                "status": "running",
                "progress": 5,
                "stage": "正在初始化实时刷新任务…",
                "targets": list(targets),
                "created_at": _now_iso(),
                "started_ts": now_ts,
                "finished_at": "",
                "elapsed_seconds": 0.0,
                "message": "",
                "logs": [
                    {
                        "time": dt.datetime.now().strftime("%H:%M:%S"),
                        "level": "INFO",
                        "text": f"已启动实时刷新（勾选 {len(targets)} 项数据源）",
                    }
                ],
                "result": None,
            }
            runs.insert(0, run)
            if len(runs) > 15:
                del runs[15:]
            self._save(task)
            return task, dict(run)

    def update_live_refresh_run(
        self,
        wid: str,
        task_id: str,
        run_id: str,
        *,
        progress: int | None = None,
        stage: str | None = None,
        log_msg: str | None = None,
        log_level: str = "INFO",
        status: str | None = None,
        message: str | None = None,
        result: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        with self.lock:
            try:
                task = self.get_task(wid, task_id)
            except SourceError:
                return None
            runs = task.setdefault("live_refresh_runs", [])
            run = next((r for r in runs if r.get("id") == run_id), None)
            if run is None:
                return None
            started_ts = float(run.get("started_ts") or time.time())
            run["elapsed_seconds"] = round(max(0.0, time.time() - started_ts), 2)
            if progress is not None:
                run["progress"] = max(0, min(100, int(progress)))
            if stage is not None:
                run["stage"] = str(stage)
            if log_msg:
                clean = str(log_msg).strip()
                if clean:
                    logs = run.setdefault("logs", [])
                    logs.append({
                        "time": dt.datetime.now().strftime("%H:%M:%S"),
                        "level": log_level,
                        "text": clean,
                    })
                    if len(logs) > 200:
                        del logs[:-200]
            if message is not None:
                run["message"] = str(message)
            if result is not None:
                run["result"] = result
            if status is not None:
                run["status"] = status
                if status in ("completed", "error"):
                    run["finished_at"] = _now_iso()
                    if status == "completed":
                        run["progress"] = 100
                        if result:
                            history = task.setdefault("live_refresh_history", [])
                            history.insert(0, {
                                "time": run["finished_at"],
                                "date_suffix": result.get("date_suffix", ""),
                                "targets": result.get("targets", []),
                                "summary": result.get("summary", ""),
                                "renamed_sheets": result.get("renamed_sheets", {}),
                                "abnormal_summary": result.get("abnormal_summary"),
                                "timing": result.get("timing"),
                            })
                            if len(history) > 15:
                                del history[15:]
                            self._append_log(task, f"一键实时刷新完成：{result.get('summary', '')}", "SUCCESS")
                    elif status == "error":
                        self._append_log(task, f"一键实时刷新失败：{message or '未知错误'}", "ERROR")
            self._save(task)
            return task

    def delete_task(self, wid: str, task_id: str) -> None:
        task = self.get_task(wid, task_id)
        if task["status"] in ("preparing", "calculating"):
            raise SourceError("任务正在执行中，无法删除")
        store = project_store()
        store.purge(f"fulltime:{wid}:{task_id}", delete_files=True)
        with self.lock, self._conn() as db:
            db.execute("DELETE FROM fulltime_tasks WHERE wid=? AND id=?", (wid, task_id))

    def _next_queued_task(self) -> dict[str, Any] | None:
        with self.lock, self._conn() as db:
            row = db.execute(
                "SELECT body FROM fulltime_tasks WHERE status='queued' ORDER BY created ASC LIMIT 1"
            ).fetchone()
        return json.loads(row["body"]) if row else None

    def _worker_loop(self) -> None:
        while not self.closing.is_set():
            task = self._next_queued_task()
            if task is None:
                self.wake.wait(timeout=2.0)
                self.wake.clear()
                continue
            prepared = self._prepare_single_task(task)
            if prepared is not None:
                # 轻量流水线：下载齐套后交由后台单算表线程处理，下载线程立即拉取下一城
                self._calc_queue.put(prepared)

    def _calc_worker_loop(self) -> None:
        while not self.closing.is_set():
            try:
                item = self._calc_queue.get(timeout=1.0)
            except queue.Empty:
                continue
            if item is None:
                self._calc_queue.task_done()
                return
            task, source_files, t_all = item
            try:
                self._calculate_single_task(task, source_files, t_all)
            finally:
                self._calc_queue.task_done()

    @staticmethod
    def _derive_all_city_send_waybills(
        ref_files: list[Path],
        city: str,
        out_csv: Path,
        extra_dirs: list[Path] | None = None,
    ) -> int:
        """从问题单/欺诈单已采集的整月原始 waybills.xlsx 中并行筛选「全城送」运单并导出 CSV，免去重复拉取。"""
        from concurrent.futures import ThreadPoolExecutor
        import fastexcel
        import polars as pl

        candidate_roots: list[Path] = []
        for p in ref_files:
            try:
                candidate_roots.append(Path(p).resolve().parent)
            except Exception:
                continue
        for d in (extra_dirs or ()):
            try:
                candidate_roots.append(Path(d).resolve())
            except Exception:
                continue

        issue_dir: Path | None = None
        seen_roots: set[Path] = set()
        for root_dir in candidate_roots:
            if root_dir in seen_roots:
                continue
            seen_roots.add(root_dir)
            # 极速通道（~0.02s）：优先直接复用 order_sources 内存聚合时顺手导出的全城送 CSV，避免重读 13 份原始 xlsx
            pre_csv = root_dir / "原始资料" / city / "order_processed" / f"{city}-全城送运单_auto.csv"
            if pre_csv.is_file() and pre_csv.stat().st_size > 32:
                import shutil
                out_csv.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(pre_csv, out_csv)
                with open(out_csv, "rb") as fp_cnt:
                    line_cnt = sum(1 for _ in fp_cnt)
                if line_cnt > 1:
                    return line_cnt - 1
            cand = root_dir / "原始资料" / city / "issue_orders"
            if cand.is_dir():
                issue_dir = cand
                break
        if issue_dir is None:
            return 0

        wb_files = sorted(issue_dir.glob("*/waybills.xlsx"))
        if not wb_files:
            return 0

        want_cols = ("运单id", "运单号", "配送标品", "标品", "订单距离(km)", "配送距离", "骑手配送距离", "欺诈是否成立")

        def _extract_one(xlsx_path: Path) -> list[pl.DataFrame]:
            parts: list[pl.DataFrame] = []
            ex = fastexcel.read_excel(str(xlsx_path))
            for sn in ex.sheet_names:
                # 先读取表头（0 行）以仅加载所需列，跳过其余 ~69 列大幅加速
                hdr_sh = ex.load_sheet(sn, n_rows=0)
                avail = list(hdr_sh.to_polars().columns)
                use_cols = [c for c in want_cols if c in avail]
                prod_col = next((c for c in ("配送标品", "标品") if c in use_cols), None)
                if not prod_col:
                    continue
                sh = ex.load_sheet(sn, use_columns=use_cols, dtypes="string")
                df = sh.to_polars()
                sub = df.filter(pl.col(prod_col).fill_null("").str.contains("全城送"))
                if sub.height > 0:
                    parts.append(sub)
            return parts

        all_parts: list[pl.DataFrame] = []
        workers = min(4, len(wb_files))
        if workers > 1:
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ft-wb-derive") as pool:
                for chunk in pool.map(_extract_one, wb_files):
                    all_parts.extend(chunk)
        else:
            for p in wb_files:
                all_parts.extend(_extract_one(p))

        if not all_parts:
            return 0

        merged = pl.concat(all_parts, how="diagonal_relaxed")
        wb_col = next((c for c in ("运单id", "运单号") if c in merged.columns), None)
        if wb_col:
            merged = merged.unique(subset=[wb_col], keep="first", maintain_order=True)

        out_csv.parent.mkdir(parents=True, exist_ok=True)
        tmp_csv = out_csv.with_name(f".{out_csv.name}.{threading.get_ident()}.part")
        try:
            with open(tmp_csv, "wb") as fp:
                fp.write(b"\xef\xbb\xbf")
                merged.write_csv(fp)
            tmp_csv.replace(out_csv)
        finally:
            tmp_csv.unlink(missing_ok=True)
        return int(merged.height)

    def _acquire_sources(self, task: dict[str, Any]) -> dict[str, list[Path]]:
        """Schedule & wait for required Fengshen + Lanorange downloads via download_jobs."""
        from download_jobs import get_manager

        manager = get_manager()
        owner = task["owner"]
        city = task["city"]
        month = task["month"]
        start, end = task["start"], task["end"]
        required = [ds for ds in (task.get("required_datasets") or []) if ds not in _REMOVED_DOWNLOAD_DATASETS]
        collected: dict[str, list[Path]] = {ds: [] for ds in required}
        collected.setdefault("fraud", [])

        use_cache = bool(task.get("use_cache", False))
        # 仅在显式启用缓存时，重试任务自动复用本次已齐套且磁盘文件仍在的资料
        reused_keys: set[str] = set()
        if use_cache:
            for mat in task.get("materials") or []:
                if not isinstance(mat, dict):
                    continue
                ds_key = str(mat.get("key") or "")
                if ds_key not in required:
                    continue
                existing = self._existing_ready_paths(mat)
                if not existing:
                    continue
                if ds_key == "problem":
                    has_detail_xlsx = any(
                        p.suffix.lower() == ".xlsx" and "汇总" not in p.name
                        for p in existing
                    )
                    if not has_detail_xlsx:
                        try:
                            rebuilt = rebuild_problem_deliverables_from_prepared(
                                existing,
                                city,
                                exclude_separation=bool(task.get("exclude_separation", True)),
                            )
                        except Exception as exc:
                            self._append_log(
                                task,
                                f"旧缓存离线重建多子表问题单明细失败（将重新拉取问题单）：{exc}",
                                "WARN",
                            )
                            rebuilt = None
                        if rebuilt and rebuilt.get("detail") and rebuilt["detail"].is_file():
                            extra_paths = [
                                p for p in (rebuilt.get("detail"), rebuilt.get("summary"))
                                if p is not None and p.is_file() and p not in existing
                            ]
                            existing = list(existing) + extra_paths
                            mat["file_paths"] = [str(p) for p in existing]
                            self._append_log(
                                task,
                                "检测到旧缓存缺少多子表问题单明细，已从本地分片缓存离线重建完成",
                                "INFO",
                            )
                        else:
                            self._append_log(
                                task,
                                "旧缓存缺少多子表问题单明细且无本地分片缓存，本次将重新拉取问题单",
                                "INFO",
                            )
                            continue
                collected.setdefault(ds_key, []).extend(existing)
                reused_keys.add(ds_key)
        if reused_keys:
            reused_labels = "、".join(DATASET_LABELS_CN.get(k, k) for k in required if k in reused_keys)
            self._append_log(task, f"重试复用已就绪资料（跳过重复下载）：{reused_labels}", "INFO")
        elif not use_cache:
            self._append_log(task, "未启用缓存：本次将直拉平台最新数据（不使用本地运单缓存与资料复用）", "INFO")

        pending_required = [ds for ds in required if ds not in reused_keys]

        fs_datasets = [
            ds for ds in pending_required
            if not ds.startswith("lcmdr_") and ds not in ("rider_detail_next", "rider_detail_prev", "payment_binding")
        ]
        need_payment_binding = ("payment_binding" in pending_required) and not bool(task.get("skip_payment_binding", False))
        if "payment_binding" in pending_required and not need_payment_binding:
            self._append_log(task, "已按选项跳过「骑手支付绑定」拉取", "INFO")
        lo_datasets = [ds for ds in pending_required if ds.startswith("lcmdr_")]
        need_next_detail = "rider_detail_next" in pending_required
        need_prev_detail = "rider_detail_prev" in pending_required

        yesterday_str = (dt.date.today() - dt.timedelta(days=1)).isoformat()
        fs_issue_datasets = [ds for ds in fs_datasets if ds in ("problem", "fraud")]
        fs_waybill_datasets = [ds for ds in fs_datasets if ds == "delivery_waybill"]
        fs_bill_datasets = [ds for ds in fs_datasets if ds not in ("problem", "fraud", "delivery_waybill")]
        need_curr_detail_capped = False
        if "rider_detail" in fs_bill_datasets and end > yesterday_str:
            fs_bill_datasets = [ds for ds in fs_bill_datasets if ds != "rider_detail"]
            need_curr_detail_capped = True
        total_stages = sum(
            bool(x) for x in (
                fs_bill_datasets, need_payment_binding, need_curr_detail_capped, need_next_detail, need_prev_detail,
                fs_issue_datasets, fs_waybill_datasets, lo_datasets,
            )
        ) or 1
        completed_stages = 0
        collect_lock = threading.Lock()

        def _check_stopped():
            ev = self._stop_flags.get(task["id"])
            if ev and ev.is_set():
                raise SourceError("任务已手动暂停/停止")

        def _set_material(key: str, **updates: Any) -> None:
            mats = task.setdefault("materials", _init_materials(required, bool(task.get("skip_payment_binding", False))))
            for m in mats:
                if m.get("key") == key:
                    m.update(updates)
                    break

        def _submit_and_wait(label: str, payload: dict[str, Any], target_keys: list[str], key_override: str | None = None):
            nonlocal completed_stages
            _check_stopped()
            payload = {**payload, "_payroll_suppress_dated_delivery": True}
            stage_t0 = time.monotonic()
            item_t0: dict[str, float] = {}
            item_frozen_elapsed: dict[str, float] = {}
            for tk in target_keys:
                _set_material(tk, status="running", detail=f"已提交{label}，等待执行…")
            self._append_log(task, f"正在拉取{label}（{city} / {payload.get('start', month)} ~ {payload.get('end', month)}）...")
            run = manager.create(owner, payload)
            run_id = run["id"]
            with self.lock:
                self._active_runs.setdefault(task["id"], set()).add((owner, run_id))
            deadline = time.time() + 1800
            last_action = ""
            seen_sub_logs = 0
            try:
                while time.time() < deadline:
                    _check_stopped()
                    latest = manager.get_run(owner, run_id)
                    status = str(latest.get("status") or "")
                    changed = False
                    # 增量透传底层下载子任务的详细日志
                    sub_logs = latest.get("logs") or []
                    if len(sub_logs) > seen_sub_logs:
                        for entry in sub_logs[seen_sub_logs:]:
                            if isinstance(entry, dict):
                                txt = str(entry.get("message") or entry.get("text") or "").strip()
                                lvl = str(entry.get("level") or "INFO").upper()
                            else:
                                txt = str(entry).strip()
                                lvl = "INFO"
                            if txt and _should_forward_sub_log(txt, lvl):
                                self._append_log(task, f"[{label}] {txt}", lvl)
                        seen_sub_logs = len(sub_logs)
                        changed = True

                    now_m = time.monotonic()
                    items = latest.get("items") or []
                    done_items = 0
                    running_item = None
                    for it in items:
                        it_st = str(it.get("status") or "")
                        it_ds = key_override or str(it.get("dataset") or "")
                        raw_el = it.get("elapsed_seconds")
                        real_el = round(float(raw_el), 1) if isinstance(raw_el, (int, float)) else None
                        if it_st in ("running", "downloading", "exporting"):
                            running_item = it
                            if it_ds not in item_t0:
                                item_t0[it_ds] = now_m
                            live_el = real_el if real_el is not None else round(now_m - item_t0[it_ds], 1)
                            _set_material(it_ds, status="running", elapsed_seconds=live_el, detail=str(it.get("phase") or it.get("message") or "正在导出下载…"))
                            changed = True
                        elif it_st in ("success", "completed"):
                            done_items += 1
                            if it_ds not in item_frozen_elapsed:
                                item_frozen_elapsed[it_ds] = real_el if real_el is not None else round(now_m - item_t0.get(it_ds, stage_t0), 1)
                            _set_material(it_ds, status="ready", detail="下载完成", elapsed_seconds=item_frozen_elapsed[it_ds])
                        elif it_st in ("failed", "error"):
                            done_items += 1
                            if it_ds not in item_frozen_elapsed:
                                item_frozen_elapsed[it_ds] = real_el if real_el is not None else round(now_m - item_t0.get(it_ds, stage_t0), 1)
                            _set_material(it_ds, status="error", elapsed_seconds=item_frozen_elapsed[it_ds], detail=str(it.get("error") or it.get("message") or "下载失败"))
                        elif it_st == "skipped":
                            done_items += 1
                            _set_material(it_ds, status="skipped", elapsed_seconds=0.0, detail=str(it.get("message") or "已跳过"))

                    stage_frac = (done_items / len(items)) if items else 0.15
                    pct = 10 + int(((completed_stages + stage_frac) / total_stages) * 45)
                    detail_hint = ""
                    if running_item:
                        ds_code = str(running_item.get("dataset") or "")
                        detail_hint = f" · 正在处理 {DATASET_LABELS_CN.get(ds_code, ds_code)}"
                    elif items:
                        detail_hint = f" ({done_items}/{len(items)})"
                    action_text = f"齐套「{label}」{detail_hint}"
                    if changed or action_text != last_action or pct != task.get("progress"):
                        last_action = action_text
                        self._update_progress(task, pct, action_text)

                    if status in ("success", "partial", "completed"):
                        stage_elapsed = round(time.monotonic() - stage_t0, 1)
                        # 等待 download_jobs._summary_best_effort -> publish_delivery 彻底落定，
                        # 避免在文件从临时工作区移动至正式发布目录的窗口期内捕获过期路径（如 attendance_detail 竞态丢失）
                        events_map = getattr(manager, "_events", None)
                        if isinstance(events_map, dict):
                            pub_wait_deadline = time.monotonic() + 15.0
                            while run_id in events_map and time.monotonic() < pub_wait_deadline:
                                time.sleep(0.1)
                        files_by_ds: dict[str, list[dict[str, str]]] = {}
                        for f in latest.get("files") or []:
                            ds = key_override or str(f.get("dataset") or "")
                            fid = str(f.get("id") or "")
                            fpath: Path | None = None
                            cand = manager.deliveries.location(run_id, fid)
                            if cand and Path(cand).is_file():
                                fpath = Path(cand)
                            if fpath is None:
                                try:
                                    resolved_p, _ = manager.get_file(owner, run_id, fid, verify_integrity=False)
                                    fpath = Path(resolved_p)
                                except Exception:
                                    fpath = None
                            if fpath and fpath.is_file():
                                with collect_lock:
                                    if "欺诈单" in fpath.name or ds == "fraud":
                                        collected.setdefault("fraud", []).append(fpath)
                                    elif ds in collected:
                                        collected[ds].append(fpath)
                                    elif key_override:
                                        collected.setdefault(key_override, []).append(fpath)
                                files_by_ds.setdefault(ds, []).append({"name": fpath.name, "run_id": run_id, "file_id": fid, "path": str(fpath)})
                        for tk in target_keys:
                            f_infos = files_by_ds.get(tk) or []
                            # 优先保留该项自身的精准耗时，绝不统一覆盖为整批总耗时
                            exact_el = item_frozen_elapsed.get(tk)
                            if exact_el is None:
                                match_it = next((it for it in items if (key_override or str(it.get("dataset") or "")) == tk), None)
                                raw_e = match_it.get("elapsed_seconds") if match_it else None
                                exact_el = round(float(raw_e), 1) if isinstance(raw_e, (int, float)) else stage_elapsed
                            if f_infos:
                                _set_material(
                                    tk,
                                    status="ready",
                                    elapsed_seconds=exact_el,
                                    filename="、".join(x["name"] for x in f_infos[:2]),
                                    detail=f"已就绪（{len(f_infos)} 个文件）",
                                    run_id=f_infos[0]["run_id"],
                                    file_id=f_infos[0]["file_id"],
                                    file_paths=[x["path"] for x in f_infos],
                                )
                            else:
                                _set_material(tk, status="error", elapsed_seconds=exact_el, detail="未获取到文件")
                                if tk not in ("rider_monthly", "delivery_fee"):
                                    task.setdefault("warnings", []).append(f"{DATASET_LABELS_CN.get(tk, tk)} 未获取到文件（已跳过继续生成）")
                        completed_stages += 1
                        self._append_log(task, f"{label}拉取完成（状态：{status}，获取有效文件 {sum(len(v) for v in files_by_ds.values())} 个，本批总耗时 {stage_elapsed}s）")
                        for core_key in ("rider_monthly", "delivery_fee"):
                            if core_key in target_keys and not collected.get(core_key):
                                raise SourceError(f"核心资料「{DATASET_LABELS_CN.get(core_key, core_key)}」未获取到文件，已中止核算（不输出空表）")
                        return
                    if status in ("error", "failed", "cancelled"):
                        msg = str(latest.get("error") or latest.get("message") or f"{label}下载失败")
                        stage_elapsed = round(time.monotonic() - stage_t0, 1)
                        for tk in target_keys:
                            exact_el = item_frozen_elapsed.get(tk, stage_elapsed)
                            _set_material(tk, status="error", elapsed_seconds=exact_el, detail=msg[:80])
                        completed_stages += 1
                        self._append_log(task, f"{label}未完成：{msg}", "WARN")
                        if "rider_monthly" in target_keys or "delivery_fee" in target_keys:
                            raise SourceError(f"核心风神资料下载失败：{msg}")
                        task.setdefault("warnings", []).append(f"{label}下载未完成：{msg[:60]}（已继续生成）")
                        return
                    time.sleep(0.8)
                try:
                    manager.cancel(owner, run_id)
                except Exception:
                    pass
                timeout_el = round(time.monotonic() - stage_t0, 1)
                for tk in target_keys:
                    exact_el = item_frozen_elapsed.get(tk, timeout_el)
                    _set_material(tk, status="error", elapsed_seconds=exact_el, detail=f"{label}下载超时，已终止旧任务")
                self._save(task)
                raise SourceError(f"{label}下载超时")
            finally:
                with self.lock:
                    runs = self._active_runs.get(task["id"])
                    if runs is not None:
                        runs.discard((owner, run_id))
                        if not runs:
                            self._active_runs.pop(task["id"], None)

        # 并发启动新蓝橙（独立平台通道，不阻塞风神下载）
        lo_thread: threading.Thread | None = None
        if lo_datasets:
            def _run_lo():
                try:
                    _submit_and_wait(
                        "新蓝橙人员档案与离职请假",
                        {
                            "cities": [city],
                            "datasets": lo_datasets,
                            "start": start,
                            "end": end,
                            "months": [month],
                            "_payroll_child_internal": True,
                        },
                        lo_datasets,
                    )
                except Exception as exc:
                    self._append_log(task, f"新蓝橙数据拉取异常：{exc}", "WARN")
            lo_thread = threading.Thread(target=_run_lo, name=f"ft-lo-{task['id'][:8]}", daemon=True)
            lo_thread.start()

        from workspace_context import spawn_in_context
        bg_threads: list[threading.Thread] = []
        bg_fatal_errors: list[Exception] = []

        # 通道 C（独立 rider_detail 通道）：在途月当月截断至昨日 + 次月 + 上月骑手详情，与主账单/运单完全并行
        if need_curr_detail_capped or need_next_detail or need_prev_detail:
            def _run_rider_details() -> None:
                if need_curr_detail_capped:
                    if start > yesterday_str:
                        _set_material("rider_detail", status="skipped", elapsed_seconds=0.0, detail="当月平台明细尚未产出，已自动跳过")
                        self._append_log(task, f"当月骑手详情起止日（{start}）晚于昨日（{yesterday_str}），已自动跳过", "INFO")
                    else:
                        self._append_log(task, f"核算月份为在途月，当月骑手详情截止日自动截断至昨日：{start} ~ {yesterday_str}", "INFO")
                        curr_payload = {
                            "cities": [city],
                            "datasets": ["rider_detail"],
                            "start": start,
                            "end": yesterday_str,
                            "months": [month],
                            "exclude_separation": bool(task.get("exclude_separation", True)),
                            "_payroll_child_internal": True,
                            "_payroll_shared_collection": True,
                            "_payroll_bypass_broker_op": True,
                        }
                        try:
                            _submit_and_wait("风神当月骑手详情", curr_payload, ["rider_detail"], key_override="rider_detail")
                        except Exception as exc:
                            self._append_log(task, f"当月骑手详情遇瞬时异常，等待 2s 自动重试：{exc}", "WARN")
                            time.sleep(2.0)
                            try:
                                _submit_and_wait("风神当月骑手详情", curr_payload, ["rider_detail"], key_override="rider_detail")
                            except Exception as retry_exc:
                                self._append_log(task, f"当月骑手详情拉取异常（不影响主工资表）：{retry_exc}", "WARN")

                if need_next_detail:
                    n_start, n_end = _next_month_date_range(month)
                    if n_start > yesterday_str:
                        _set_material("rider_detail_next", status="skipped", elapsed_seconds=0.0, detail="次月尚未开始，已自动跳过")
                        self._append_log(task, f"次月骑手详情日期（{n_start}）尚未到达，已自动跳过", "INFO")
                    else:
                        next_payload = {
                            "cities": [city],
                            "datasets": ["rider_detail"],
                            "start": n_start,
                            "end": n_end,
                            "months": [n_start[:7]],
                            "exclude_separation": bool(task.get("exclude_separation", True)),
                            "_payroll_child_internal": True,
                            "_payroll_shared_collection": True,
                            "_payroll_bypass_broker_op": True,
                        }
                        try:
                            _submit_and_wait(
                                "风神次月骑手详情",
                                next_payload,
                                ["rider_detail_next"],
                                key_override="rider_detail_next",
                            )
                        except Exception as exc:
                            self._append_log(task, f"次月骑手详情遇瞬时异常，等待 2s 自动重试：{exc}", "WARN")
                            time.sleep(2.0)
                            try:
                                _submit_and_wait(
                                    "风神次月骑手详情",
                                    next_payload,
                                    ["rider_detail_next"],
                                    key_override="rider_detail_next",
                                )
                            except Exception as retry_exc:
                                bg_fatal_errors.append(retry_exc)

                if need_prev_detail:
                    p_start, p_end = _prev_month_date_range(month)
                    prev_payload = {
                        "cities": [city],
                        "datasets": ["rider_detail"],
                        "start": p_start,
                        "end": p_end,
                        "months": [p_start[:7]],
                        "exclude_separation": bool(task.get("exclude_separation", True)),
                        "_payroll_child_internal": True,
                        "_payroll_shared_collection": True,
                        "_payroll_bypass_broker_op": True,
                    }
                    try:
                        _submit_and_wait(
                            "风神上月骑手详情",
                            prev_payload,
                            ["rider_detail_prev"],
                            key_override="rider_detail_prev",
                        )
                    except Exception as exc:
                        self._append_log(task, f"上月骑手详情遇瞬时异常，等待 2s 自动重试：{exc}", "WARN")
                        time.sleep(2.0)
                        try:
                            _submit_and_wait(
                                "风神上月骑手详情",
                                prev_payload,
                                ["rider_detail_prev"],
                                key_override="rider_detail_prev",
                            )
                        except Exception as retry_exc:
                            self._append_log(task, f"上月骑手详情拉取跳过（不影响主工资表）：{retry_exc}", "WARN")

            t_det = spawn_in_context(_run_rider_details, name=f"ft-det-{task['id'][:8]}")
            t_det.start()
            bg_threads.append(t_det)

        # 通道 D（独立风神运单通道）：问题单/欺诈单 与 全城送运单 互斥串行防串单，同时与账单/蓝橙/详情并行
        if fs_issue_datasets or fs_waybill_datasets:
            def _run_waybill_lane() -> None:
                nonlocal completed_stages
                if fs_issue_datasets:
                    issue_payload = {
                        "cities": [city],
                        "datasets": fs_issue_datasets,
                        "start": start,
                        "end": end,
                        "months": [month],
                        "exclude_separation": bool(task.get("exclude_separation", True)),
                        "refresh_history": True,
                        "order_export_concurrency": 3,
                        "_payroll_child_internal": True,
                        "_payroll_shared_collection": True,
                        "_payroll_bypass_broker_op": True,
                        "_payroll_export_all_city_send": False,
                        "_payroll_include_problem_detail": True,
                    }
                    try:
                        _submit_and_wait("风神问题单与欺诈单", issue_payload, fs_issue_datasets)
                    except Exception as exc:
                        if is_rate_limit_or_transient(exc):
                            self._append_log(task, f"风神问题单/欺诈单遇限流或瞬时异常，已终止旧任务，等待 2s 断点续传重试（复用已下完批次）：{exc}", "WARN")
                            time.sleep(2.0)
                            retry_issue_payload = {
                                **issue_payload,
                                "refresh_history": False,
                                "_resume_batch_cache": True,
                            }
                            try:
                                _submit_and_wait("风神问题单与欺诈单", retry_issue_payload, fs_issue_datasets)
                                exc = None
                            except Exception as retry_exc:
                                exc = retry_exc
                        if exc is not None:
                            self._append_log(task, f"风神问题单/欺诈单异常：{exc}", "WARN")
                            task.setdefault("warnings", []).append(f"问题单/欺诈单拉取异常：{str(exc)[:60]}")

                if fs_waybill_datasets:
                    # 若本任务已通过问题单/欺诈单采集了整月全量运单，直接本地并行提取全城送子集（免去重复远程拉取）
                    derived_ok = False
                    if bool(task.get("uses_all_city_send", False)) and (collected.get("problem") or collected.get("fraud")):
                        t_drv = time.monotonic()
                        try:
                            staging_wb = self.root / "backend/.local_downloads/workspaces/fulltime" / task["wid"] / task["id"]
                            staging_wb.mkdir(parents=True, exist_ok=True)
                            derived_csv = staging_wb / f"运单数据_全城送_{city}_{start}至{end}.csv"
                            ref_files = list(collected.get("fraud") or []) + list(collected.get("problem") or [])
                            drv_rows = self._derive_all_city_send_waybills(ref_files, city, derived_csv)
                            if drv_rows > 0 and derived_csv.is_file():
                                drv_el = round(time.monotonic() - t_drv, 1)
                                with collect_lock:
                                    collected.setdefault("delivery_waybill", []).append(derived_csv)
                                _set_material(
                                    "delivery_waybill",
                                    status="ready",
                                    elapsed_seconds=drv_el,
                                    filename=derived_csv.name,
                                    detail=f"复用问题单全量运单提取（{drv_rows} 条，免重复拉取）",
                                    file_paths=[str(derived_csv)],
                                )
                                completed_stages += 1
                                self._append_log(
                                    task,
                                    f"风神全城送运单已直接从问题单全量运单提取完成（{drv_rows} 条，耗时 {drv_el}s，免重复拉取平台）",
                                )
                                derived_ok = True
                        except Exception as drv_exc:
                            self._append_log(task, f"复用问题单运单提取全城送失败，自动回退平台拉取：{drv_exc}", "WARN")

                    if not derived_ok:
                        waybill_payload = {
                            "cities": [city],
                            "datasets": fs_waybill_datasets,
                            "start": start,
                            "end": end,
                            "months": [month],
                            "exclude_separation": bool(task.get("exclude_separation", True)),
                            "waybill_all_city_send": bool(task.get("uses_all_city_send", False)),
                            "_payroll_child_internal": True,
                            "_payroll_shared_collection": True,
                            "_payroll_bypass_broker_op": True,
                        }
                        try:
                            _submit_and_wait("风神全城送运单", waybill_payload, fs_waybill_datasets)
                        except Exception as exc:
                            self._append_log(task, f"风神全城送运单异常：{exc}", "WARN")
                            task.setdefault("warnings", []).append(f"全城送运单拉取异常：{str(exc)[:60]}")

            t_wb = spawn_in_context(_run_waybill_lane, name=f"ft-wb-{task['id'][:8]}")
            t_wb.start()
            bg_threads.append(t_wb)

        # 通道 B（主线程）：风神账单与明细资料 -> 骑手支付绑定
        if fs_bill_datasets:
            fs_payload = {
                "cities": [city],
                "datasets": fs_bill_datasets,
                "start": start,
                "end": end,
                "months": [month],
                "exclude_separation": bool(task.get("exclude_separation", True)),
                "_payroll_child_internal": True,
                "_payroll_shared_collection": True,
                "_payroll_bypass_broker_op": True,
            }
            _submit_and_wait("风神账单与明细资料", fs_payload, fs_bill_datasets)

        if need_payment_binding:
            try:
                _submit_and_wait(
                    "骑手支付绑定",
                    {
                        "cities": [city],
                        "datasets": ["payment_binding"],
                        "task_kind": "generate",
                        "generation_target": "payment_binding",
                        "start": start,
                        "end": end,
                        "months": [month],
                        "_payroll_child_internal": True,
                    },
                    ["payment_binding"],
                    key_override="payment_binding",
                )
            except Exception as exc:
                self._append_log(task, f"骑手支付绑定跳过：{exc}", "WARN")

        if lo_thread is not None:
            lo_thread.join(timeout=600)
        for t_bg in bg_threads:
            t_bg.join(timeout=900)
        if bg_fatal_errors:
            raise bg_fatal_errors[0]

        return collected

    def _mark_task_failed(self, task: dict[str, Any], exc: Exception) -> None:
        ev = self._stop_flags.pop(task["id"], None)
        if ev and ev.is_set():
            task["status"] = "interrupted"
            task["current_action"] = "已手动暂停/停止，可随时重试"
            task["finished_at"] = _now_iso()
            self._save(task)
            return
        task["status"] = "error"
        task["current_action"] = str(exc)
        task["finished_at"] = _now_iso()
        self._append_log(task, f"全职核算失败：{exc}", "ERROR")
        self._save(task)

    def _prepare_single_task(self, task: dict[str, Any]) -> tuple[dict[str, Any], dict[str, list[Path]], float] | None:
        t_all = time.monotonic()
        self.current_task = task
        try:
            task["status"] = "preparing"
            task["progress"] = 10
            task["current_action"] = "正在自动齐套风神全量账单与新蓝橙人员数据..."
            task.setdefault("materials", _init_materials(list(task.get("required_datasets") or []), bool(task.get("skip_payment_binding", False))))
            task.setdefault("timing", {"download_seconds": None, "calc_seconds": None, "total_seconds": None})
            self._save(task)

            t_dl = time.monotonic()
            source_files = self._acquire_sources(task)
            task["timing"]["download_seconds"] = round(time.monotonic() - t_dl, 1)

            task["status"] = "calculating"
            task["progress"] = 55
            task["current_action"] = "资料已齐套，等待后台核算写表..."
            self._save(task)
            return task, source_files, t_all
        except Exception as exc:
            self._mark_task_failed(task, exc)
            return None
        finally:
            if self.current_task is task:
                self.current_task = None

    def _calculate_single_task(self, task: dict[str, Any], source_files: dict[str, list[Path]], t_all: float) -> None:
        try:
            ev = self._stop_flags.get(task["id"])
            if ev and ev.is_set():
                raise SourceError("任务已手动暂停/停止")
            task["status"] = "calculating"
            task["progress"] = 55
            task["current_action"] = "资料已齐套，正在写入全职工资表并延展内置公式..."
            self._save(task)

            t_calc = time.monotonic()
            tpl_path = fulltime_template_path(self.root, task["city"])
            staging_dir = self.root / "backend/.local_downloads/workspaces/fulltime" / task["wid"] / task["id"]
            staging_dir.mkdir(parents=True, exist_ok=True)
            store = project_store()
            target_dir = fulltime_category_dir(task["city"], task["month"], store=store, project_name=task["project"])

            month_short = task["month"].split("-")[-1].lstrip("0") if "-" in task["month"] else task["month"]
            # 仅当模板需要全城送或「距离」列（如三亚全城送订单、韶关订单距离(km)）时，直接从本次采集的
            # prepared/*_waybills.parquet（无需单独生成全城送文件）或本地运单缓存提供运单距离
            need_waybill_for_calc = bool(task.get("uses_all_city_send", False))
            if not need_waybill_for_calc:
                try:
                    tpl_spec = inspect_fulltime_template(tpl_path, city=task["city"])
                    deliv_s = next((s for s in tpl_spec.source_sheets if s.role == "delivery_fee"), None)
                    need_waybill_for_calc = bool(
                        tpl_spec.uses_all_city_send
                        or (deliv_s is not None and any("距离" in str(h) for h in deliv_s.headers))
                        or any(
                            s.role in ("dongguan_rtmart_reward", "tianjin_distance_subsidy")
                            for s in tpl_spec.source_sheets
                        )
                    )
                except Exception:
                    need_waybill_for_calc = True
            if need_waybill_for_calc and not source_files.get("delivery_waybill"):
                from fulltime_audit_backup import _locate_prepared_waybill_parquets
                prep_refs = [
                    Path(p)
                    for k in ("problem", "fraud")
                    for p in (source_files.get(k) or [])
                    if Path(p).is_file()
                ]
                pq_files = _locate_prepared_waybill_parquets(prep_refs, task["city"]) if prep_refs else []
                if pq_files:
                    source_files = {**source_files, "delivery_waybill": pq_files}
                elif bool(task.get("use_cache", False)) or bool(source_files.get("problem")):
                    stamp_now = dt.datetime.now().strftime("%m%d")
                    cached_wb_csv = target_dir / "核算数据源" / f"{month_short}月运单详情{stamp_now}.csv"
                    try:
                        wb_cnt = export_cleaned_waybills_csv(
                            owner=task["owner"],
                            city=task["city"],
                            start=task["start"],
                            end=task["end"],
                            out_csv=cached_wb_csv,
                            exclude_separation=bool(task.get("exclude_separation", True)),
                            prepared_ref_paths=prep_refs,
                        )
                        if wb_cnt > 0 and cached_wb_csv.is_file():
                            source_files = {**source_files, "delivery_waybill": [cached_wb_csv]}
                    except Exception:
                        pass

            # 二次路径自愈校验：若任意已采集文件在算表前被发布/迁移至正式目录，自动通过 DeliveryStore 重定位
            try:
                from download_jobs import get_manager as _get_dl_manager

                _dl_mgr = _get_dl_manager()
                _mat_by_key = {
                    str(m.get("key") or ""): m
                    for m in (task.get("materials") or [])
                    if isinstance(m, dict)
                }
                healed_sources: dict[str, list[Path]] = {}
                for ds_k, ds_paths in source_files.items():
                    fixed_list: list[Path] = []
                    mat_meta = _mat_by_key.get(ds_k) or {}
                    m_rid = str(mat_meta.get("run_id") or "")
                    m_fid = str(mat_meta.get("file_id") or "")
                    for orig_p in ds_paths:
                        p_obj = Path(orig_p)
                        if p_obj.is_file():
                            fixed_list.append(p_obj)
                            continue
                        relocated = _dl_mgr.deliveries.relocated(p_obj)
                        if relocated and Path(relocated).is_file():
                            fixed_list.append(Path(relocated))
                            continue
                        if m_rid and m_fid:
                            pub_p = _dl_mgr.deliveries.location(m_rid, m_fid)
                            if pub_p and Path(pub_p).is_file():
                                fixed_list.append(Path(pub_p))
                                continue
                            try:
                                res_p, _ = _dl_mgr.get_file(task["owner"], m_rid, m_fid, verify_integrity=False)
                                if Path(res_p).is_file():
                                    fixed_list.append(Path(res_p))
                                    continue
                            except Exception:
                                pass
                        fixed_list.append(p_obj)
                    healed_sources[ds_k] = fixed_list
                source_files = healed_sources
            except Exception:
                pass

            # 自动加载该城市+月份已持久化的薪资方案与首跑日期（若有则直接写入，无需重复导入）
            saved_plan = load_salary_plan(self.root, wid=task["wid"], city=task["city"], month=task["month"])
            salary_plan_map = saved_plan if isinstance(saved_plan, dict) else None
            if salary_plan_map:
                self._append_log(
                    task,
                    f"已自动加载持久化薪资方案（匹配索引 {len(salary_plan_map)} 条）",
                )
            roster_export_path = target_dir / f"{month_short}月{task['city']}发薪名单与方案判定.xlsx"

            calc_kwargs = dict(
                city=task["city"],
                month=task["month"],
                template_path=tpl_path,
                source_files=source_files,
                output_dir=staging_dir,
                exclude_separation=bool(task.get("exclude_separation", True)),
                salary_plan_map=salary_plan_map,
                roster_export_path=roster_export_path,
                log_cb=lambda msg, lvl="INFO": self._append_log(task, msg, lvl),
                progress_cb=lambda pct, msg: self._update_progress(task, 55 + int(pct * 40), msg),
            )
            # 若启用进程池隔离，立即与算表阶段并行在后台启动「核算数据源」归档（工资表一落盘即解锁打开目录与下载）
            from fulltime_audit_backup import plan_audit_backup_items

            use_async_backup = (generate_monthly_audit_backups is _ORIG_AUDIT_BACKUP and process_pool_allowed())
            planned_bk_items = plan_audit_backup_items(task["month"], source_files, city=task["city"])
            backup_state: dict[str, Any] = {
                "done": False,
                "calc_done": False,
                "backups": [],
                "items": planned_bk_items,
                "current": "",
                "elapsed": 0.0,
            }
            backup_lock = threading.Lock()
            t_backup_start = time.monotonic()

            def _on_backup_progress(items_snap: list[dict[str, Any]], current_name: str) -> None:
                with backup_lock:
                    backup_state["items"] = items_snap
                    backup_state["current"] = current_name
                    task["audit_backup_items"] = items_snap
                    task["audit_backup_current"] = current_name
                    if backup_state["calc_done"] and not backup_state["done"] and task.get("status") == "calculating":
                        done_n = sum(1 for it in items_snap if it.get("status") in ("done", "error"))
                        tot_n = max(1, len(items_snap))
                        pct_bk = 95 + min(4, int((done_n / tot_n) * 4))
                        tip = f"正在归档核算数据源（{done_n}/{tot_n}）：{current_name}" if current_name else f"正在归档核算数据源（{done_n}/{tot_n}）"
                        task["progress"] = pct_bk
                        task["current_action"] = tip
                        task["timing"]["calc_seconds"] = round(time.monotonic() - t_calc, 1)
                        task["timing"]["total_seconds"] = round(time.monotonic() - t_all, 1)
                        self._save(task)

            bg_bk_thread: threading.Thread | None = None
            if use_async_backup:
                backup_src_snapshot = {k: list(v) for k, v in source_files.items()}
                target_dir.mkdir(parents=True, exist_ok=True)
                task["audit_backup_items"] = planned_bk_items
                task["audit_backup_current"] = ""

                def _bg_archive_worker() -> None:
                    bks: list[dict[str, Any]] = []
                    try:
                        bks = generate_monthly_audit_backups_isolated(
                            owner=task["owner"],
                            city=task["city"],
                            month=task["month"],
                            start=task["start"],
                            end=task["end"],
                            source_files=backup_src_snapshot,
                            target_dir=Path(target_dir),
                            exclude_separation=bool(task.get("exclude_separation", True)),
                            log_cb=lambda msg, lvl="INFO": self._append_log(task, msg, lvl),
                            progress_cb=_on_backup_progress,
                            timeout_seconds=2400.0,
                        )
                    except Exception as _bk_exc:
                        self._append_log(task, f"核算数据源归档异常（不影响工资表）：{_bk_exc}", "WARN")
                    el = round(time.monotonic() - t_backup_start, 1)
                    with backup_lock:
                        # 确保终态收敛：归档结束/超时后，不再残留任何 running 状态项
                        final_items: list[dict[str, Any]] = []
                        for it in (backup_state.get("items") or []):
                            it_copy = dict(it)
                            if it_copy.get("status") == "running":
                                it_copy["status"] = "error"
                                if not it_copy.get("detail"):
                                    it_copy["detail"] = "归档未完成（已终止）"
                            final_items.append(it_copy)
                        backup_state["items"] = final_items
                        backup_state["backups"] = bks
                        backup_state["elapsed"] = el
                        backup_state["done"] = True
                        backup_state["current"] = ""

                bg_bk_thread = threading.Thread(target=_bg_archive_worker, name=f"ft-bg-bk-{task['id'][:8]}", daemon=True)
                bg_bk_thread.start()

            if run_fulltime_calculation is _ORIG_RUN_FULLTIME_CALC and process_pool_allowed():
                result = run_fulltime_calculation_isolated(**calc_kwargs, stop_event=ev)
            else:
                result = run_fulltime_calculation(**calc_kwargs)
            task["timing"]["calc_seconds"] = round(time.monotonic() - t_calc, 1)
            task["timing"]["total_seconds"] = round(time.monotonic() - t_all, 1)

            # 发布到独立归类目录：outputs/fengshen_downloads/全职核算/淘宝闪购/{城市}/{YYYY-MM}/
            delivery_key = f"fulltime:{task['wid']}:{task['id']}"
            out_file = Path(result["out_file"]).resolve()
            dest_folder = store.publish(
                delivery_key,
                task["created_at"],
                f"全职核算_{task['project']}_{task['city']}_{task['month']}",
                [{"run_id": delivery_key, "id": "fulltime_payroll", "path": str(out_file), "name": out_file.name, "city": "", "dataset": "全职核算"}],
                include_manifest=False,
                shared_folder=target_dir,
            )
            published_file = store.location(delivery_key, "fulltime_payroll") or (dest_folder / out_file.name)

            if not use_async_backup:
                self._update_progress(task, 96, "正在归档核算数据源（配送单 / 骑手考勤 / 运单详情 / 问题单及原始清单）...")
                t_backup = time.monotonic()
                backups: list[dict[str, Any]] = []
                try:
                    backups = generate_monthly_audit_backups(
                        owner=task["owner"],
                        city=task["city"],
                        month=task["month"],
                        start=task["start"],
                        end=task["end"],
                        source_files={k: list(v) for k, v in source_files.items()},
                        target_dir=Path(dest_folder),
                        exclude_separation=bool(task.get("exclude_separation", True)),
                        log_cb=lambda msg, lvl="INFO": self._append_log(task, msg, lvl),
                        progress_cb=_on_backup_progress,
                    )
                except Exception as _bk_exc:
                    self._append_log(task, f"核算数据源归档异常（不影响工资表）：{_bk_exc}", "WARN")
                task["timing"]["backup_seconds"] = round(time.monotonic() - t_backup, 1)
                task["timing"]["calc_seconds"] = round(time.monotonic() - t_calc, 1)
                task["timing"]["total_seconds"] = round(time.monotonic() - t_all, 1)
                backup_state["backups"] = backups
                backup_state["done"] = True
                backup_state["current"] = ""

            if bg_bk_thread is not None:
                with backup_lock:
                    backup_state["calc_done"] = True
                    already_done = bool(backup_state["done"])
                    cur_bk = str(backup_state.get("current") or "")
                    items_now = list(backup_state.get("items") or [])
                if not already_done:
                    done_n = sum(1 for it in items_now if it.get("status") in ("done", "error"))
                    tot_n = len(items_now)
                    wait_tip = (
                        f"正在归档核算数据源（{done_n}/{tot_n}）：{cur_bk}"
                        if cur_bk and tot_n > 0
                        else "正在归档核算数据源，完成后释放工资表..."
                    )
                    self._update_progress(task, 96, wait_tip)
                    bg_bk_thread.join()

            with backup_lock:
                task["status"] = "completed"
                task["progress"] = 100
                task["finished_at"] = _now_iso()
                task["stats"] = result["stats"]
                task["audit_backups"] = list(backup_state["backups"])
                task["audit_backup_items"] = list(backup_state["items"])
                task["audit_backup_current"] = ""
                task["audit_backups_pending"] = False
                if use_async_backup:
                    task["timing"]["backup_seconds"] = backup_state["elapsed"]
                # 核算生成耗时包含归档耗时，并同步更新总耗时
                task["timing"]["calc_seconds"] = round(time.monotonic() - t_calc, 1)
                task["timing"]["total_seconds"] = round(time.monotonic() - t_all, 1)
                task["current_action"] = f"全职核算完成：{published_file.name}"
                task["output_dir"] = str(dest_folder)
                task["output_file"] = str(published_file)
                task["output_filename"] = published_file.name
                if roster_export_path.is_file():
                    task["roster_export_file"] = str(roster_export_path)
                    task["roster_export_filename"] = roster_export_path.name
                if salary_plan_map:
                    task["salary_plan_info"] = {
                        "time": _now_iso(),
                        "filename": "已自动加载持久化薪资方案",
                        "filled_plan_rows": len(salary_plan_map),
                        "filled_date_rows": 0,
                        "matched_rows": len(salary_plan_map),
                        "total_rows": result["stats"].get("roster_rows", 0),
                    }
                self._append_log(task, f"全职核算完成，已输出：{published_file.name}", "SUCCESS")
        except Exception as exc:
            self._mark_task_failed(task, exc)

    def _run_single_task(self, task: dict[str, Any]) -> None:
        prepared = self._prepare_single_task(task)
        if prepared is not None:
            self._calculate_single_task(*prepared)

    def _update_progress(self, task: dict[str, Any], pct: int, msg: str) -> None:
        task["progress"] = max(0, min(99, int(pct)))
        task["current_action"] = msg
        self._save(task)


def get_fulltime_queue() -> FulltimePayrollQueue:
    global _QUEUE_SINGLETON
    with _QUEUE_LOCK:
        if _QUEUE_SINGLETON is None:
            _QUEUE_SINGLETON = FulltimePayrollQueue()
        return _QUEUE_SINGLETON
