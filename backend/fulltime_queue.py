"""Independent queue and automatic material acquisition orchestrator for full-time payroll."""
from __future__ import annotations

import calendar
from contextlib import contextmanager
import datetime as dt
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any
import uuid

from delivery_store import DeliveryStore, project_store
from download_archive import archive_component
from fulltime_processor import run_fulltime_calculation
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
    "rider_detail_next": "次月骑手详情",
    "attendance_detail": "骑手出勤",
    "payment_binding": "骑手支付绑定",
    "invitation_records": "线上拉新",
    "material_rental": "物资租用登记",
    "lcmdr_archive": "蓝橙骑手档案",
    "lcmdr_exit": "蓝橙骑手离职",
    "lcmdr_leave": "蓝橙骑手请假",
    "lcmdr_type_change": "蓝橙兼全职变更",
    # 兼容历史任务展示
    "lcmdr_rider_archive": "蓝橙骑手档案",
    "lcmdr_resign_leave": "蓝橙离职请假",
    "lcmdr_employment_change": "蓝橙兼全职变更",
}


def _init_materials(required: list[str], skip_payment_binding: bool) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for ds in required:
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
        self._stop_flags: dict[str, threading.Event] = {}
        self._active_runs: dict[str, tuple[str, str]] = {}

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
        logs.append({
            "time": dt.datetime.now().strftime("%H:%M:%S"),
            "level": level,
            "text": message,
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
                "required_datasets": spec.required_datasets,
                "exclude_separation": bool(exclude_separation),
                "skip_payment_binding": bool(skip_payment_binding),
                "materials": _init_materials(spec.required_datasets, bool(skip_payment_binding)),
                "timing": {"download_seconds": None, "calc_seconds": None, "total_seconds": None},
                "warnings": [],
                "problem_exclude_history": [],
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
        active = self._active_runs.get(task_id)
        if active:
            try:
                from download_jobs import get_manager
                get_manager().cancel(active[0], active[1])
            except Exception:
                pass
        task["status"] = "interrupted"
        task["current_action"] = "已手动暂停/停止，可随时重试"
        task["finished_at"] = _now_iso()
        self._append_log(task, "任务已手动暂停/停止", "WARN")
        return task

    def retry_task(self, wid: str, task_id: str) -> dict[str, Any]:
        task = self.get_task(wid, task_id)
        if task["status"] in ("preparing", "calculating"):
            raise SourceError("任务正在执行中，无需重试")
        self._stop_flags.pop(task_id, None)
        task["status"] = "queued"
        task["progress"] = 0
        task["current_action"] = "已重新入队，等待执行"
        task["finished_at"] = None
        task["materials"] = _init_materials(
            list(task.get("required_datasets") or []),
            bool(task.get("skip_payment_binding", False)),
        )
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
            self._run_single_task(task)

    def _acquire_sources(self, task: dict[str, Any]) -> dict[str, list[Path]]:
        """Schedule & wait for required Fengshen + Lanorange downloads via download_jobs."""
        from download_jobs import get_manager

        manager = get_manager()
        owner = task["owner"]
        city = task["city"]
        month = task["month"]
        start, end = task["start"], task["end"]
        required = list(task.get("required_datasets") or [])
        collected: dict[str, list[Path]] = {ds: [] for ds in required}
        collected.setdefault("fraud", [])

        fs_datasets = [
            ds for ds in required
            if not ds.startswith("lcmdr_") and ds not in ("rider_detail_next", "payment_binding")
        ]
        need_payment_binding = ("payment_binding" in required) and not bool(task.get("skip_payment_binding", False))
        if "payment_binding" in required and not need_payment_binding:
            self._append_log(task, "已按选项跳过「骑手支付绑定」拉取", "INFO")
        lo_datasets = [ds for ds in required if ds.startswith("lcmdr_")]
        need_next_detail = "rider_detail_next" in required

        fs_order_datasets = [ds for ds in fs_datasets if ds in ("problem", "fraud", "delivery_waybill")]
        fs_bill_datasets = [ds for ds in fs_datasets if ds not in ("problem", "fraud", "delivery_waybill")]
        total_stages = sum(
            bool(x) for x in (fs_order_datasets, fs_bill_datasets, need_payment_binding, need_next_detail, lo_datasets)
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
            stage_t0 = time.monotonic()
            item_t0: dict[str, float] = {}
            item_frozen_elapsed: dict[str, float] = {}
            for tk in target_keys:
                _set_material(tk, status="running", detail=f"已提交{label}，等待执行…")
            self._append_log(task, f"正在拉取{label}（{city} / {payload.get('start', month)} ~ {payload.get('end', month)}）...")
            run = manager.create(owner, payload)
            run_id = run["id"]
            self._active_runs[task["id"]] = (owner, run_id)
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
                            if txt:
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
                        files_by_ds: dict[str, list[dict[str, str]]] = {}
                        for f in latest.get("files") or []:
                            ds = key_override or str(f.get("dataset") or "")
                            fid = str(f.get("id") or "")
                            fpath: Path | None = None
                            try:
                                resolved_p, _ = manager.get_file(owner, run_id, fid, verify_integrity=False)
                                fpath = Path(resolved_p)
                            except Exception:
                                cand = manager.deliveries.location(run_id, fid)
                                if cand and Path(cand).is_file():
                                    fpath = Path(cand)
                            if fpath and fpath.is_file():
                                with collect_lock:
                                    if "欺诈单" in fpath.name or ds == "fraud":
                                        collected.setdefault("fraud", []).append(fpath)
                                    elif ds in collected:
                                        collected[ds].append(fpath)
                                    elif key_override:
                                        collected.setdefault(key_override, []).append(fpath)
                                files_by_ds.setdefault(ds, []).append({"name": fpath.name, "run_id": run_id, "file_id": fid})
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
                raise SourceError(f"{label}下载超时")
            finally:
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
                        },
                        lo_datasets,
                    )
                except Exception as exc:
                    self._append_log(task, f"新蓝橙数据拉取异常：{exc}", "WARN")
            lo_thread = threading.Thread(target=_run_lo, name=f"ft-lo-{task['id'][:8]}", daemon=True)
            lo_thread.start()

        # 1. 并发启动风神「问题单 / 欺诈单 / 全城送运单」通道（与账单明细接口独立，大幅压缩总下载耗时）
        order_thread: threading.Thread | None = None
        order_errors: list[Exception] = []
        if fs_order_datasets:
            def _run_orders():
                try:
                    _submit_and_wait(
                        "风神问题单与运单资料",
                        {
                            "cities": [city],
                            "datasets": fs_order_datasets,
                            "start": start,
                            "end": end,
                            "months": [month],
                            "exclude_separation": bool(task.get("exclude_separation", True)),
                            "waybill_all_city_send": bool(task.get("uses_all_city_send", False)),
                        },
                        fs_order_datasets,
                    )
                except Exception as exc:
                    order_errors.append(exc)
            order_thread = threading.Thread(target=_run_orders, name=f"ft-ord-{task['id'][:8]}", daemon=True)
            order_thread.start()

        # 2. 主线程并行执行风神「账单 / 配送费 / 违规扣款 / 当月骑手详情 / 线上拉新」+ 支付绑定 + 次月详情
        if fs_bill_datasets:
            fs_payload = {
                "cities": [city],
                "datasets": fs_bill_datasets,
                "start": start,
                "end": end,
                "months": [month],
                "exclude_separation": bool(task.get("exclude_separation", True)),
            }
            _submit_and_wait("风神账单与明细资料", fs_payload, fs_bill_datasets)

        # 2.5 骑手支付绑定（独立生成任务）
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
                    },
                    ["payment_binding"],
                    key_override="payment_binding",
                )
            except Exception as exc:
                self._append_log(task, f"骑手支付绑定跳过：{exc}", "WARN")

        # 3. 风神次月骑手详情
        if need_next_detail:
            n_start, n_end = _next_month_date_range(month)
            _submit_and_wait(
                "风神次月骑手详情",
                {
                    "cities": [city],
                    "datasets": ["rider_detail"],
                    "start": n_start,
                    "end": n_end,
                    "months": [n_start[:7]],
                    "exclude_separation": bool(task.get("exclude_separation", True)),
                },
                ["rider_detail_next"],
                key_override="rider_detail_next",
            )

        if order_thread is not None:
            order_thread.join(timeout=900)
            if order_errors:
                self._append_log(task, f"风神问题单/运单通道异常：{order_errors[0]}", "WARN")
                task.setdefault("warnings", []).append(f"问题单/运单拉取异常：{str(order_errors[0])[:60]}")

        if lo_thread is not None:
            lo_thread.join(timeout=600)

        return collected

    def _run_single_task(self, task: dict[str, Any]) -> None:
        t_all = time.monotonic()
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
            task["current_action"] = "资料已齐套，正在写入全职工资表并延展内置公式..."
            self._save(task)

            t_calc = time.monotonic()
            tpl_path = fulltime_template_path(self.root, task["city"])
            staging_dir = self.root / "backend/.local_downloads/workspaces/fulltime" / task["wid"] / task["id"]
            staging_dir.mkdir(parents=True, exist_ok=True)

            result = run_fulltime_calculation(
                city=task["city"],
                month=task["month"],
                template_path=tpl_path,
                source_files=source_files,
                output_dir=staging_dir,
                exclude_separation=bool(task.get("exclude_separation", True)),
                log_cb=lambda msg, lvl="INFO": self._append_log(task, msg, lvl),
                progress_cb=lambda pct, msg: self._update_progress(task, 55 + int(pct * 40), msg),
            )
            task["timing"]["calc_seconds"] = round(time.monotonic() - t_calc, 1)
            task["timing"]["total_seconds"] = round(time.monotonic() - t_all, 1)

            # 发布到独立归类目录：outputs/fengshen_downloads/全职核算/淘宝闪购/{城市}/{YYYY-MM}/
            store = project_store()
            delivery_key = f"fulltime:{task['wid']}:{task['id']}"
            target_dir = fulltime_category_dir(task["city"], task["month"], store=store, project_name=task["project"])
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

            task["status"] = "completed"
            task["progress"] = 100
            task["current_action"] = f"全职核算完成：{published_file.name}"
            task["finished_at"] = _now_iso()
            task["stats"] = result["stats"]
            task["output_dir"] = str(dest_folder)
            task["output_file"] = str(published_file)
            task["output_filename"] = published_file.name
            self._save(task)
        except Exception as exc:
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
