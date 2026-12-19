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
