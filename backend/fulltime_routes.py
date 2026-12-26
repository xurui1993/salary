"""FastAPI routes for full-time payroll queue and full-time template management."""
from __future__ import annotations

from pathlib import Path
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

from download_accounts import require_permission
from fulltime_queue import get_fulltime_queue
from parttime_source import ROOT, SourceError
from template_library import (
    TemplateError,
    delete_fulltime_template,
    fulltime_template_path,
    list_fulltime_templates,
    save_fulltime_template,
)
from workspace_context import current_workspace

router = APIRouter(prefix="/api/fulltime")


class FulltimeSubmitPayload(BaseModel):
    cities: list[str]
    month: str
    exclude_separation: bool = True
    skip_payment_binding: bool = False
    use_cache: bool = False


class FulltimeTemplateUploadPayload(BaseModel):
    city: str
    file_base64: str


class FulltimeProblemExcludePayload(BaseModel):
    filename: str
    file_base64: str


class FulltimeVisibilityPayload(BaseModel):
    ids: list[str]
    restore: bool = False


class FulltimePermanentDeletePayload(BaseModel):
    ids: list[str]
    delete_files: bool = True


class FulltimeBatchDownloadPayload(BaseModel):
    ids: list[str]


class FulltimeSalaryPlanImportPayload(BaseModel):
    filename: str
    file_base64: str


class FulltimeLiveRefreshPayload(BaseModel):
    targets: list[str] = ["rider_monthly", "payment_binding", "rider_detail_next", "lcmdr_exit_live"]


class FulltimeLiveRefreshUploadPayload(BaseModel):
    city: str
    month: str
    filename: str
    file_base64: str
    targets: list[str] = ["rider_monthly", "payment_binding", "rider_detail_next", "lcmdr_exit_live"]
    exclude_separation: bool = True


# ─── 全职模板管理接口 ───────────────────────────────────────────────────────

@router.get("/templates")
def api_list_fulltime_templates(request: Request):
    require_permission(request, "payroll")
    return list_fulltime_templates(ROOT)


@router.post("/templates")
async def api_save_fulltime_template(payload: FulltimeTemplateUploadPayload, request: Request):
    require_permission(request, "payroll")
    try:
        return save_fulltime_template(ROOT, payload.city, payload.file_base64)
    except TemplateError as err:
        raise HTTPException(err.status, str(err)) from err


@router.get("/templates/{filename}/download")
async def api_download_fulltime_template(filename: str, request: Request):
    require_permission(request, "payroll")
    try:
        path = fulltime_template_path(ROOT, filename)
    except TemplateError as err:
        raise HTTPException(err.status, str(err)) from err
    encoded = quote(path.name)
    return FileResponse(
        path,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded}"},
    )


@router.delete("/templates/{filename}")
async def api_delete_fulltime_template(filename: str, request: Request):
    require_permission(request, "payroll")
    try:
        return delete_fulltime_template(ROOT, filename)
    except TemplateError as err:
        raise HTTPException(err.status, str(err)) from err


# ─── 全职核算队列接口 ───────────────────────────────────────────────────────

@router.get("/queue")
async def api_list_fulltime_queue(request: Request, hidden: int = 0):
    user = require_permission(request, "payroll")
    wid = current_workspace()
    queue = get_fulltime_queue()
    owner = None if user.get("role") == "admin" else user.get("username")
    tasks, hidden_count = queue.list_tasks(wid, owner=owner, hidden=bool(hidden))
    return {"success": True, "tasks": tasks, "hidden_count": hidden_count}


@router.post("/queue/visibility")
async def api_fulltime_visibility(payload: FulltimeVisibilityPayload, request: Request):
    require_permission(request, "payroll")
    wid = current_workspace()
    count = get_fulltime_queue().set_visibility(wid, payload.ids, restore=payload.restore)
    return {"success": True, "updated": count}


@router.post("/queue/permanent-delete")
async def api_fulltime_permanent_delete(payload: FulltimePermanentDeletePayload, request: Request):
    require_permission(request, "payroll")
    wid = current_workspace()
    deleted = get_fulltime_queue().delete_tasks(wid, payload.ids, delete_files=payload.delete_files)
    return {"success": True, "deleted": deleted}


@router.post("/queue/batch-download")
async def api_fulltime_batch_download(payload: FulltimeBatchDownloadPayload, request: Request):
    import io
    import zipfile
    from fastapi.responses import StreamingResponse

    require_permission(request, "payroll")
    wid = current_workspace()
    queue = get_fulltime_queue()
    files: list[Path] = []
    for tid in payload.ids:
        try:
            task = queue.get_task(wid, tid)
        except SourceError:
            continue
        p = Path(str(task.get("output_file") or ""))
        if p.is_file():
            files.append(p)
    if not files:
        raise HTTPException(404, "所选任务中没有可下载的全职工资表")
    if len(files) == 1:
        encoded = quote(files[0].name)
        return FileResponse(
            files[0],
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded}"},
        )
    buf = io.BytesIO()
    used: set[str] = set()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for f in files:
            arcname = f.name
            idx = 2
            while arcname in used:
                arcname = f"{f.stem}_{idx}{f.suffix}"
                idx += 1
            used.add(arcname)
            zf.write(f, arcname=arcname)
    buf.seek(0)
    encoded = quote(f"全职薪资表批量打包_{len(files)}份.zip")
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded}"},
    )


@router.post("/queue/submit")
async def api_submit_fulltime_queue(payload: FulltimeSubmitPayload, request: Request):
    user = require_permission(request, "payroll")
    wid = current_workspace()
    queue = get_fulltime_queue()
    try:
        tasks = queue.submit(
            wid=wid,
            owner=str(user.get("username") or "admin"),
            cities=payload.cities,
            month=payload.month,
            exclude_separation=payload.exclude_separation,
            skip_payment_binding=payload.skip_payment_binding,
            use_cache=payload.use_cache,
        )
        return {"success": True, "tasks": tasks}
    except (SourceError, TemplateError) as err:
        raise HTTPException(getattr(err, "status", 400), str(err)) from err


@router.get("/queue/{task_id}")
async def api_get_fulltime_task(task_id: str, request: Request):
    require_permission(request, "payroll")
    wid = current_workspace()
    try:
        task = get_fulltime_queue().get_task(wid, task_id)
        return {"success": True, "task": task}
    except SourceError as err:
        raise HTTPException(404, str(err)) from err


@router.post("/queue/{task_id}/stop")
async def api_stop_fulltime_task(task_id: str, request: Request):
    require_permission(request, "payroll")
    wid = current_workspace()
    try:
        task = get_fulltime_queue().stop_task(wid, task_id)
        return {"success": True, "task": task}
    except SourceError as err:
        raise HTTPException(400, str(err)) from err


@router.post("/queue/{task_id}/retry")
async def api_retry_fulltime_task(task_id: str, request: Request):
    require_permission(request, "payroll")
    wid = current_workspace()
    try:
        task = get_fulltime_queue().retry_task(wid, task_id)
        return {"success": True, "task": task}
    except SourceError as err:
        raise HTTPException(400, str(err)) from err


@router.post("/queue/{task_id}/delete")
async def api_delete_fulltime_task(task_id: str, request: Request):
    require_permission(request, "payroll")
    wid = current_workspace()
    try:
        get_fulltime_queue().delete_task(wid, task_id)
        return {"success": True, "deleted": task_id}
    except SourceError as err:
        raise HTTPException(400, str(err)) from err


@router.get("/queue/{task_id}/download")
async def api_download_fulltime_result(task_id: str, request: Request):
    require_permission(request, "payroll")
    wid = current_workspace()
    try:
        task = get_fulltime_queue().get_task(wid, task_id)
    except SourceError as err:
        raise HTTPException(404, str(err)) from err
    out_file = Path(str(task.get("output_file") or ""))
    if not out_file.is_file():
        raise HTTPException(404, "未找到该全职核算批次的工资表文件")
    encoded = quote(out_file.name)
    return FileResponse(
        out_file,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded}"},
    )


@router.post("/queue/{task_id}/open-dir")
async def api_open_fulltime_dir(task_id: str, request: Request):
    import os
    import sys

    require_permission(request, "payroll")
    wid = current_workspace()
    try:
        task = get_fulltime_queue().get_task(wid, task_id)
    except SourceError as err:
        raise HTTPException(404, str(err)) from err
    target_dir = Path(str(task.get("output_dir") or ""))
    if not target_dir.is_dir():
        out_file = Path(str(task.get("output_file") or ""))
        if out_file.is_file():
            target_dir = out_file.parent
    if not target_dir.is_dir():
        raise HTTPException(404, "结果目录尚未生成")
    opened = False
    client_host = request.client.host if request.client else ""
    if sys.platform == "win32" and client_host in ("127.0.0.1", "::1", "localhost", ""):
        try:
            os.startfile(str(target_dir))
            opened = True
        except OSError:
            opened = False
    return {"success": True, "opened": opened, "path": str(target_dir)}


@router.get("/queue/{task_id}/materials/download-all")
async def api_download_all_fulltime_materials(task_id: str, request: Request):
    import zipfile
    from download_jobs import get_manager

    require_permission(request, "payroll")
    wid = current_workspace()
    try:
        task = get_fulltime_queue().get_task(wid, task_id)
    except SourceError as err:
        raise HTTPException(404, str(err)) from err

    manager = get_manager()
    collected_files: list[tuple[Path, str]] = []
    seen_paths: set[str] = set()
    for mat in task.get("materials") or []:
        if not isinstance(mat, dict) or mat.get("status") != "ready":
            continue
        label = str(mat.get("label") or mat.get("key") or "资料")
        added_this = False
        for raw_p in mat.get("file_paths") or []:
            p = Path(str(raw_p))
            if p.is_file() and str(p) not in seen_paths:
                seen_paths.add(str(p))
                collected_files.append((p, f"{label}_{p.name}" if label not in p.name else p.name))
                added_this = True
        if not added_this and mat.get("run_id") and mat.get("file_id"):
            try:
                p_str, fname = manager.get_file(task["owner"], mat["run_id"], mat["file_id"], verify_integrity=False)
                p = Path(p_str)
                if p.is_file() and str(p) not in seen_paths:
                    seen_paths.add(str(p))
                    collected_files.append((p, f"{label}_{fname}" if label not in fname else fname))
            except Exception:
                continue

    if not collected_files:
        raise HTTPException(404, "当前批次暂无已就绪的原始资料文件可打包")

    buf = io.BytesIO()
    used_names: set[str] = set()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
        for fpath, arc in collected_files:
            arc_name = arc
            idx = 2
            while arc_name in used_names:
                arc_name = f"{Path(arc).stem}_{idx}{Path(arc).suffix}"
                idx += 1
            used_names.add(arc_name)
            zf.write(fpath, arcname=arc_name)
    buf.seek(0)
    zip_name = f"{task.get('city', '全职')}_{task.get('month', '')}_全职原始资料包.zip"
    encoded = quote(zip_name)
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded}"},
    )


@router.post("/queue/{task_id}/materials/open-dir")
async def api_open_fulltime_materials_dir(task_id: str, request: Request):
    import os
    import sys

    require_permission(request, "payroll")
    wid = current_workspace()
    try:
        task = get_fulltime_queue().get_task(wid, task_id)
    except SourceError as err:
        raise HTTPException(404, str(err)) from err

    target_dir: Path | None = None
    for mat in task.get("materials") or []:
        if not isinstance(mat, dict):
            continue
        for raw_p in mat.get("file_paths") or []:
            p = Path(str(raw_p))
            if p.is_file():
                target_dir = p.parent
                break
        if target_dir is not None:
            break
    if target_dir is None or not target_dir.is_dir():
        out_dir = Path(str(task.get("output_dir") or ""))
        if out_dir.is_dir():
            target_dir = out_dir
    if target_dir is None or not target_dir.is_dir():
        raise HTTPException(404, "该批次尚未生成本地资料目录")

    opened = False
    client_host = request.client.host if request.client else ""
    if sys.platform == "win32" and client_host in ("127.0.0.1", "::1", "localhost", ""):
        try:
            os.startfile(str(target_dir))
            opened = True
        except OSError:
            opened = False
    return {"success": True, "opened": opened, "path": str(target_dir)}


@router.get("/queue/{task_id}/materials/{material_key}/download")
async def api_download_fulltime_material(task_id: str, material_key: str, request: Request):
    from download_jobs import get_manager

    require_permission(request, "payroll")
    wid = current_workspace()
    try:
        task = get_fulltime_queue().get_task(wid, task_id)
    except SourceError as err:
        raise HTTPException(404, str(err)) from err
    mat = next((m for m in (task.get("materials") or []) if m.get("key") == material_key), None)
    if not mat or not mat.get("run_id") or not mat.get("file_id"):
        raise HTTPException(404, "该资料项尚未就绪或无对应下载文件")
    try:
        path, name = get_manager().get_file(task["owner"], mat["run_id"], mat["file_id"], verify_integrity=False)
    except Exception as exc:
        raise HTTPException(404, f"原始资料文件不可用：{exc}") from exc
    encoded = quote(name)
    return FileResponse(
        path,
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded}"},
    )


@router.post("/queue/{task_id}/exclude-problem-orders")
async def api_exclude_fulltime_problem_orders(
    task_id: str,
    payload: FulltimeProblemExcludePayload,
    request: Request,
):
    import base64
    import shutil
    import tempfile
    from delivery_store import digest as file_digest, project_store
    from payroll_post_actions import _collect_sse_generator_in_thread
    from tasks import run_remove_problem_orders_gen

    require_permission(request, "payroll")
    wid = current_workspace()
    queue = get_fulltime_queue()
    try:
        task = queue.get_task(wid, task_id)
    except SourceError as err:
        raise HTTPException(404, str(err)) from err

    if task.get("status") != "completed":
        raise HTTPException(409, "仅支持对已完成的全职核算任务执行问题单剔除")
    salary_path = Path(str(task.get("output_file") or ""))
    if not salary_path.is_file():
        raise HTTPException(404, "未找到该批次的全职工资表文件")

    try:
        raw_bytes = base64.b64decode(payload.file_base64)
    except Exception as exc:
        raise HTTPException(400, "剔除名单文件编码无效") from exc
    if not raw_bytes:
        raise HTTPException(400, "上传的剔除名单文件为空")

    suffix = Path(payload.filename or "problem.xlsx").suffix.lower() or ".xlsx"
    if suffix not in (".xlsx", ".xls", ".csv"):
        raise HTTPException(400, "仅支持上传 .xlsx / .xls / .csv 格式的剔除名单")

    with tempfile.TemporaryDirectory(prefix="ft_exclude_") as tmp:
        tmp_dir = Path(tmp)
        problem_path = tmp_dir / f"problem_exclude{suffix}"
        problem_path.write_bytes(raw_bytes)
        working_copy = tmp_dir / salary_path.name
        shutil.copy2(salary_path, working_copy)

        ok, message, logs, _stats = await _collect_sse_generator_in_thread(
            lambda: run_remove_problem_orders_gen(str(working_copy), str(problem_path))
        )
        if not ok:
            raise HTTPException(400, message or "问题单剔除未完成")

        shutil.copy2(working_copy, salary_path)
        store = project_store()
        with store.db() as db:
            db.execute(
                "UPDATE artifacts SET sha256=?, bytes=? WHERE task_key=? AND file_id='fulltime_payroll'",
                (file_digest(salary_path), salary_path.stat().st_size, f"fulltime:{wid}:{task_id}"),
            )

    updated = queue.record_problem_exclude(wid, task_id, message or "问题单剔除完成", logs)
    return {"success": True, "message": message or "问题单剔除完成", "logs": logs, "task": updated}


# ─── 发薪名单导出 / 薪资方案导入 / 一键实时数据刷新 ─────────────────────────

@router.get("/queue/{task_id}/roster-export")
async def api_download_fulltime_roster_export(task_id: str, request: Request):
    require_permission(request, "payroll")
    wid = current_workspace()
    try:
        task = get_fulltime_queue().get_task(wid, task_id)
    except SourceError as err:
        raise HTTPException(404, str(err)) from err

    roster_file = Path(str(task.get("roster_export_file") or ""))
    if not roster_file.is_file():
        out_dir = Path(str(task.get("output_dir") or ""))
        if out_dir.is_dir():
            cands = sorted(out_dir.glob("*发薪名单与方案判定*.xlsx"))
            if cands:
                roster_file = cands[0]
    if not roster_file.is_file():
        raise HTTPException(404, "未找到该批次的 5 表发薪名单文件（旧任务需重新生成一次）")
    encoded = quote(roster_file.name)
    return FileResponse(
        roster_file,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded}"},
    )


@router.get("/salary-plans")
async def api_list_fulltime_salary_plans(request: Request, month: Optional[str] = None):
    from fulltime_plan_store import list_salary_plans

    require_permission(request, "payroll")
    wid = current_workspace()
    plans = list_salary_plans(ROOT, wid=wid, month=month)
    return {"success": True, "plans": plans}


@router.post("/queue/{task_id}/import-salary-plan")
async def api_import_fulltime_salary_plan(
    task_id: str,
    payload: FulltimeSalaryPlanImportPayload,
    request: Request,
):
    import asyncio
    import base64
    import tempfile
    from delivery_store import digest as file_digest, project_store
    from fulltime_plan_store import apply_salary_plan_inplace, parse_salary_plan_file, save_salary_plan

    require_permission(request, "payroll")
    wid = current_workspace()
    queue = get_fulltime_queue()
    try:
        task = queue.get_task(wid, task_id)
    except SourceError as err:
        raise HTTPException(404, str(err)) from err

    if task.get("status") != "completed":
        raise HTTPException(409, "仅支持对已完成的全职核算任务导入薪资方案")
    salary_path = Path(str(task.get("output_file") or ""))
    if not salary_path.is_file():
        raise HTTPException(404, "未找到该批次的全职工资表文件")

    try:
        raw_bytes = base64.b64decode(payload.file_base64)
    except Exception as exc:
        raise HTTPException(400, "薪资方案文件编码无效") from exc
    if not raw_bytes:
        raise HTTPException(400, "上传的薪资方案文件为空")

    suffix = Path(payload.filename or "salary_plan.xlsx").suffix.lower() or ".xlsx"
    if suffix not in (".xlsx", ".xls", ".csv"):
        raise HTTPException(400, "仅支持上传 .xlsx / .xls / .csv 格式的薪资方案文件")

    def _do_import() -> dict:
        with tempfile.TemporaryDirectory(prefix="ft_plan_") as tmp:
            plan_path = Path(tmp) / f"salary_plan{suffix}"
            plan_path.write_bytes(raw_bytes)
            parsed = parse_salary_plan_file(plan_path)
            save_salary_plan(
                ROOT,
                wid=wid,
                city=task["city"],
                month=task["month"],
                filename=payload.filename or plan_path.name,
                parsed=parsed,
            )
            apply_res = apply_salary_plan_inplace(
                salary_path,
                city=task["city"],
                plan_map=parsed["records"],
            )
        store = project_store()
        with store.db() as db:
            db.execute(
                "UPDATE artifacts SET sha256=?, bytes=? WHERE task_key=? AND file_id='fulltime_payroll'",
                (file_digest(salary_path), salary_path.stat().st_size, f"fulltime:{wid}:{task_id}"),
            )
        return {
            "filename": payload.filename or "salary_plan.xlsx",
            "total_rows": parsed["total_rows"],
            "filled_plan_rows": parsed["filled_plan_rows"],
            "filled_date_rows": parsed["filled_date_rows"],
            "matched_rows": apply_res.get("matched_rows", 0),
            "updated_sheets": apply_res.get("updated_sheets", {}),
        }

    try:
        info = await asyncio.to_thread(_do_import)
    except ValueError as err:
        raise HTTPException(400, str(err)) from err
    except Exception as exc:
        raise HTTPException(500, f"导入薪资方案失败：{exc}") from exc

    updated_task = queue.record_salary_plan_import(wid, task_id, info)
    return {
        "success": True,
        "message": f"已原位回填薪资方案 {info['filled_plan_rows']} 条、首跑日期 {info['filled_date_rows']} 条（未重新下载数据）",
        "info": info,
        "task": updated_task,
    }


@router.post("/queue/{task_id}/refresh-live")
async def api_refresh_fulltime_live(
    task_id: str,
    payload: FulltimeLiveRefreshPayload,
    request: Request,
):
    from delivery_store import digest as file_digest, project_store
    from fulltime_live_refresh import LIVE_REFRESH_TARGETS, refresh_fulltime_live_sheets
    from workspace_context import spawn_in_context

    user = require_permission(request, "payroll")
    wid = current_workspace()
    queue = get_fulltime_queue()
    try:
        task = queue.get_task(wid, task_id)
    except SourceError as err:
        raise HTTPException(404, str(err)) from err

    if task.get("status") != "completed":
        raise HTTPException(409, "仅支持对已完成的全职核算任务执行实时数据刷新")
    salary_path = Path(str(task.get("output_file") or ""))
    if not salary_path.is_file():
        raise HTTPException(404, "未找到该批次的全职工资表文件")

    req_targets = [t for t in (payload.targets or LIVE_REFRESH_TARGETS) if t in LIVE_REFRESH_TARGETS]
    if not req_targets:
        raise HTTPException(400, "请至少勾选 1 项需要刷新的实时数据")

    owner = str(task.get("owner") or user.get("username") or "admin")
    try:
        updated_task, run = queue.start_live_refresh_run(wid, task_id, req_targets)
    except SourceError as err:
        raise HTTPException(409, str(err)) from err

    run_id = run["id"]
    city = task["city"]
    month = task["month"]
    exclude_sep = bool(task.get("exclude_separation", True))

    def _worker() -> None:
        try:
            res = refresh_fulltime_live_sheets(
                owner=owner,
                city=city,
                month=month,
                workbook_path=salary_path,
                targets=req_targets,
                exclude_separation=exclude_sep,
                log_cb=lambda msg, lvl="INFO": queue.update_live_refresh_run(
                    wid, task_id, run_id, log_msg=msg, log_level=lvl
                ),
                progress_cb=lambda pct, stage: queue.update_live_refresh_run(
                    wid, task_id, run_id, progress=pct, stage=stage
                ),
            )
            store = project_store()
            with store.db() as db:
                db.execute(
                    "UPDATE artifacts SET sha256=?, bytes=? WHERE task_key=? AND file_id='fulltime_payroll'",
                    (file_digest(salary_path), salary_path.stat().st_size, f"fulltime:{wid}:{task_id}"),
                )
            queue.update_live_refresh_run(
                wid,
                task_id,
                run_id,
                status="completed",
                progress=100,
                stage="实时数据刷新完成",
                message=res.get("summary", "实时数据刷新完成"),
                result=res,
            )
        except Exception as exc:
            queue.update_live_refresh_run(
                wid,
                task_id,
                run_id,
                status="error",
                stage="实时刷新失败",
                message=str(exc) or "实时数据刷新失败",
                log_msg=f"实时刷新异常终止：{exc}",
                log_level="ERROR",
            )

    t = spawn_in_context(_worker, name=f"ft-live-refresh-{run_id}")
    t.start()
    return {
        "success": True,
        "started": True,
        "message": "已启动后台实时数据刷新，请在「实时刷新」子页查看实时进度与日志",
        "run": run,
        "task": updated_task,
    }


@router.post("/refresh-live-upload")
async def api_refresh_fulltime_live_upload(
    payload: FulltimeLiveRefreshUploadPayload,
    request: Request,
):
    import asyncio
    import base64
    import io
    import tempfile
    from fastapi.responses import StreamingResponse
    from fulltime_live_refresh import refresh_fulltime_live_sheets

    user = require_permission(request, "payroll")
    owner = str(user.get("username") or "admin")

    try:
        raw_bytes = base64.b64decode(payload.file_base64)
    except Exception as exc:
        raise HTTPException(400, "上传的工资表文件编码无效") from exc
    if not raw_bytes:
        raise HTTPException(400, "上传的工资表文件为空")

    orig_name = Path(payload.filename or f"{payload.city}全职工资表.xlsx").name
    if Path(orig_name).suffix.lower() != ".xlsx":
        raise HTTPException(400, "仅支持上传 .xlsx 格式的全职工资表")

    def _do_upload_refresh() -> tuple[bytes, str, str]:
        with tempfile.TemporaryDirectory(prefix="ft_live_up_") as tmp:
            tmp_dir = Path(tmp)
            in_path = tmp_dir / orig_name
            in_path.write_bytes(raw_bytes)
            out_path = tmp_dir / f"{Path(orig_name).stem}_已刷新.xlsx"
            res = refresh_fulltime_live_sheets(
                owner=owner,
                city=payload.city,
                month=payload.month,
                workbook_path=in_path,
                output_path=out_path,
                targets=payload.targets,
                exclude_separation=bool(payload.exclude_separation),
            )
            stamp = res.get("date_suffix", "")
            dl_name = f"{Path(orig_name).stem}_刷新{stamp}.xlsx"
            return out_path.read_bytes(), dl_name, res.get("summary", "实时数据刷新完成")

    try:
        out_bytes, dl_name, summary = await asyncio.to_thread(_do_upload_refresh)
    except SourceError as err:
        raise HTTPException(400, str(err)) from err
    except Exception as exc:
        raise HTTPException(500, f"上传表实时刷新失败：{exc}") from exc

    encoded = quote(dl_name)
    return StreamingResponse(
        io.BytesIO(out_bytes),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{encoded}",
            "X-Refresh-Summary": quote(summary),
            "Access-Control-Expose-Headers": "Content-Disposition, X-Refresh-Summary",
        },
    )
