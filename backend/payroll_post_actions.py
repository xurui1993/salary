"""已完成兼职核算批次的后处理操作：兼职价格重刷 & 问题单剔除（复用 tasks.py 核心引擎）。"""
from __future__ import annotations

import asyncio
import base64
import binascii
import datetime as dt
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

MAX_EXCLUDE_UPLOAD_BYTES = 100 * 1024 * 1024

from binding_source_auth import SourceAuthenticationRequired
from delivery_store import digest as file_digest
from download_accounts import require_permission
from fengshen_bill import BillCollectionError
from parttime_source import ROOT, SourceError

router = APIRouter(prefix='/api/parttime/queue')


def _resolve_completed_workbook(wid: str, owner: str, key: str):
    """定位已完成兼职核算批次的主工资表文件及交付登记信息。"""
    from payroll_inputs import delivery_store, load, publish_result
    from payroll_queue import get_queue

    queue = get_queue()
    task = queue.get(wid, owner, key)
    if task.get('status') != 'completed' or not task.get('batch_id'):
        raise HTTPException(409, '仅支持对已完成的兼职核算任务执行此操作')

    batch_id = str(task['batch_id'])
    folder, state = load(wid, batch_id, owner, ROOT)
    dest_dir = publish_result(wid, folder, state)
    store = delivery_store()
    task_key = f'payroll:{wid}:{batch_id}'

    target_path: Path | None = None
    with store.db() as db:
        rows = [
            dict(r)
            for r in db.execute(
                'SELECT run_id, file_id, path, sha256, bytes FROM artifacts WHERE task_key=?',
                (task_key,),
            ).fetchall()
        ]
    for row in rows:
        p = Path(row['path'])
        if row.get('file_id') == 'payroll' and p.is_file() and p.suffix.lower() == '.xlsx':
            target_path = p
            break
    if target_path is None:
        for row in rows:
            p = Path(row['path'])
            if p.is_file() and p.suffix.lower() == '.xlsx' and '异常' not in p.name and '复核' not in p.name:
                target_path = p
                break
    if target_path is None and dest_dir and Path(dest_dir).is_dir():
        for p in sorted(Path(dest_dir).glob('*.xlsx')):
            if not p.name.startswith('.') and '异常' not in p.name and '复核' not in p.name:
                target_path = p
                break
    if target_path is None or not target_path.is_file():
        raise HTTPException(404, '未找到该批次已生成的工资表 Excel 文件')

    return queue, task, folder, state, store, task_key, target_path


def _backup_workbook(folder: Path, salary_path: Path, tag: str) -> Path:
    backup_dir = folder / 'backups'
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime('%Y%m%d_%H%M%S')
    backup_path = backup_dir / f'{salary_path.stem}_{tag}_bak_{stamp}{salary_path.suffix}'
    shutil.copy2(salary_path, backup_path)
    return backup_path


def _is_file_locked_error(exc: BaseException) -> bool:
    if isinstance(exc, PermissionError):
        return True
    winerr = getattr(exc, 'winerror', None)
    return winerr in (5, 32, 33)


def _format_post_action_error(exc: BaseException, salary_path: Path) -> tuple[int, str]:
    if _is_file_locked_error(exc):
        return (
            409,
            f'目标工资表「{salary_path.name}」正被 Excel / WPS 或其他程序打开占用，请先关闭该文件后重试',
        )
    return 500, f'执行异常：{exc}'


def _assert_workbook_writable(salary_path: Path) -> None:
    """在耗时处理前快速探测目标工资表是否被其他进程独占锁定。"""
    with salary_path.open('r+b'):
        pass


def _sync_delivery_artifact(store, task_key: str, target_path: Path) -> None:
    new_hash = file_digest(target_path)
    new_bytes = target_path.stat().st_size
    resolved = str(target_path.resolve())
    with store.db() as db:
        updated = db.execute(
            'UPDATE artifacts SET sha256 = ?, bytes = ? WHERE task_key = ? AND (path = ? OR path = ? OR LOWER(path) = LOWER(?))',
            (new_hash, new_bytes, task_key, str(target_path), resolved, resolved),
        ).rowcount
        if not updated:
            db.execute(
                "UPDATE artifacts SET sha256 = ?, bytes = ? WHERE task_key = ? AND file_id = 'payroll'",
                (new_hash, new_bytes, task_key),
            )


async def _collect_sse_generator(gen, on_log=None, on_progress=None) -> tuple[bool, str, list[dict], dict | None]:
    logs: list[dict] = []
    ok = False
    message = ''
    stats: dict | None = None
    async for raw in gen:
        if not isinstance(raw, str) or not raw.startswith('data: '):
            continue
        try:
            evt = json.loads(raw[6:])
        except ValueError:
            continue
        etype = evt.get('type')
        if etype == 'log':
            text = str(evt.get('msg') or evt.get('message') or '').strip()
            if text:
                level = str(evt.get('level') or 'INFO')
                entry = {'text': text, 'level': level}
                logs.append(entry)
                if on_log is not None:
                    on_log(text, level)
        elif etype == 'progress':
            if on_progress is not None:
                try:
                    val = float(evt.get('value', 0))
                except (ValueError, TypeError):
                    val = 0.0
                on_progress(max(0.0, min(1.0, val)), str(evt.get('text') or '').strip())
        elif etype == 'finish':
            ok = evt.get('status') == 'success'
            message = str(evt.get('result_msg') or ('操作完成' if ok else '操作未完成'))
            if isinstance(evt.get('stats'), dict):
                stats = evt['stats']
    return ok, message, logs, stats


async def _collect_sse_generator_in_thread(factory, on_log=None, on_progress=None) -> tuple[bool, str, list[dict], dict | None]:
    """在独立工作线程运行同步阻塞的 pandas/openpyxl 异步生成器，避免阻塞 FastAPI 主事件循环导致轮询无法实时读取进度与日志。"""
    def _runner():
        return asyncio.run(_collect_sse_generator(factory(), on_log=on_log, on_progress=on_progress))

    return await asyncio.to_thread(_runner)


def _months_from_plan(plan: dict) -> list[str]:
    """从批次 plan 中提取覆盖的 YYYY-MM 月份列表。"""
    start = str(plan.get('start') or '').strip()[:10]
    end = str(plan.get('end') or '').strip()[:10]
    months: list[str] = []
    if len(start) >= 7 and len(end) >= 7:
        try:
            s_year, s_mon = int(start[:4]), int(start[5:7])
            e_year, e_mon = int(end[:4]), int(end[5:7])
            y, m = s_year, s_mon
            while (y, m) <= (e_year, e_mon) and len(months) < 12:
                months.append(f'{y:04d}-{m:02d}')
                m += 1
                if m > 12:
                    y += 1
                    m = 1
        except ValueError:
            months = []
    if not months:
        mon = str(plan.get('month') or '').strip()[:7]
        if len(mon) == 7 and mon[4] == '-':
            months = [mon]
    if not months:
        months = [dt.date.today().strftime('%Y-%m')]
    return months


def _fetch_latest_mdr_price_file(plan: dict, work_dir: Path) -> Path:
    """从新蓝橙自动拉取该批次城市与周期的最新兼职价格档案。"""
    from lanorange_mdr_download import collect as mdr_collect

    city = str(plan.get('city') or '').strip()
    platform = str(plan.get('platform') or '').strip().lower()
    if not city:
        raise SourceError('批次缺少城市信息，无法自动拉取新蓝橙兼职价格档案')
    # 小象在蓝橙中为跨城市项目（非单一城市），按「全部城市」拉取覆盖全部小象门店的价格档案
    mdr_city = '全部城市' if (city == '小象' or platform == 'xiaoxiang') else city
    months = _months_from_plan(plan)

    cancelled = threading.Event()
    logs: list[str] = []

    def _log(msg, *_args, **_kwargs):
        logs.append(str(msg))

    downloaded = mdr_collect(
        'lcmdr_part_price',
        work_dir,
        _log,
        cancelled,
        city=mdr_city,
        months=months,
    )
    if downloaded is None or not Path(downloaded).is_file():
        raise SourceError(f'新蓝橙【{mdr_city}】{" / ".join(months)} 兼职价格档案暂无数据')
    return Path(downloaded)


class ExcludeProblemsPayload(BaseModel):
    filename: str
    content_base64: str


@router.post('/{key}/refresh-price')
async def refresh_payroll_price(
    key: str,
    request: Request,
):
    require_permission(request, 'payroll')
    from payroll_queue import identity
    from tasks import run_raise_price_gen

    wid, owner = identity(request)
    try:
        queue, task, folder, state, store, task_key, salary_path = _resolve_completed_workbook(wid, owner, key)
    except SourceError as exc:
        raise HTTPException(409, str(exc)) from None

    plan = task.get('plan') or state.get('plan') or {}
    city = str(plan.get('city') or '当前城市').strip()
    months_label = ' / '.join(_months_from_plan(plan))

    run_id = queue.start_post_action(
        task['id'],
        'refresh_price',
        '正在拉取新蓝橙最新价格档案…',
    )

    def _clean_log_text(text: str) -> str:
        return text.lstrip('>-> ').strip()

    import time as _time
    total_started = _time.perf_counter()
    tmp_dir = Path(tempfile.mkdtemp(prefix='payroll_price_refresh_'))
    try:
        try:
            _assert_workbook_writable(salary_path)
        except Exception as exc:
            code, err_msg = _format_post_action_error(exc, salary_path)
            queue.finish_post_action(
                task['id'], 'refresh_price', run_id, 'error', err_msg,
                action='目标工资表被占用' if code == 409 else '工资表不可写',
                log_text=f'预检失败：{err_msg}', log_level='ERROR',
            )
            raise HTTPException(code, err_msg) from None

        try:
            queue.update_post_action(task['id'], 'refresh_price', run_id, progress=15, action='正在拉取新蓝橙价格档案…')
            fetch_started = _time.perf_counter()
            price_path = await asyncio.to_thread(_fetch_latest_mdr_price_file, plan, tmp_dir)
            fetch_seconds = round(max(0.0, _time.perf_counter() - fetch_started), 2)
        except SourceAuthenticationRequired as exc:
            err_msg = str(exc) or '新蓝橙登录已失效，请先登录新蓝橙后再试'
            queue.finish_post_action(
                task['id'], 'refresh_price', run_id, 'error', err_msg,
                action='需重新登录新蓝橙', log_text=f'拉取失败：{err_msg}', log_level='ERROR',
            )
            raise HTTPException(401, err_msg) from None
        except (BillCollectionError, SourceError) as exc:
            err_msg = str(exc)
            queue.finish_post_action(
                task['id'], 'refresh_price', run_id, 'error', err_msg,
                action='拉取价格档案失败', log_text=f'拉取失败：{err_msg}', log_level='ERROR',
            )
            raise HTTPException(409, err_msg) from None
        except Exception as exc:
            err_msg = str(exc) or '拉取新蓝橙价格档案时发生异常'
            queue.finish_post_action(
                task['id'], 'refresh_price', run_id, 'error', err_msg,
                action='价格重刷异常', log_text=f'拉取失败：{err_msg}', log_level='ERROR',
            )
            raise HTTPException(500, err_msg) from None

        queue.update_post_action(
            task['id'], 'refresh_price', run_id,
            progress=35,
            action='正在比对并更新工资表单价…',
            log={'text': f'已拉取新蓝橙最新价格档案（{city} · {months_label}，耗时 {fetch_seconds:.1f}s）', 'level': 'INFO'},
        )

        working_copy = tmp_dir / salary_path.name
        shutil.copy2(salary_path, working_copy)

        def _on_gen_log(text: str, level: str) -> None:
            clean = _clean_log_text(text)
            if clean:
                queue.update_post_action(task['id'], 'refresh_price', run_id, log={'text': clean, 'level': level})

        def _on_gen_progress(val: float, text: str) -> None:
            pct = 35 + int(round(val * 55))
            queue.update_post_action(
                task['id'], 'refresh_price', run_id,
                progress=pct,
                action=text or '正在比对并更新工资表单价…',
            )

        ok, message, logs, gen_stats = await _collect_sse_generator_in_thread(
            lambda: run_raise_price_gen(str(working_copy), str(price_path)),
            on_log=_on_gen_log,
            on_progress=_on_gen_progress,
        )
        if not ok:
            err_msg = message or '兼职价格重刷未完成，请检查价格档案与工资表结构'
            queue.finish_post_action(
                task['id'], 'refresh_price', run_id, 'error', err_msg,
                action='价格重刷未完成', log_text=f'重刷未完成：{err_msg}', log_level='ERROR',
            )
            raise HTTPException(400, err_msg)

        queue.update_post_action(task['id'], 'refresh_price', run_id, progress=95, action='正在备份原成品并回写工资表…')
        backup_path = _backup_workbook(folder, salary_path, 'price')
        shutil.copy2(working_copy, salary_path)
        _sync_delivery_artifact(store, task_key, salary_path)

        total_seconds = round(max(0.0, _time.perf_counter() - total_started), 2)
        final_stats = {
            **(gen_stats or {}),
            'fetch_seconds': fetch_seconds,
            'total_seconds': total_seconds,
            'city': city,
            'months': months_label,
        }
        summary_text = f'{message}（总耗时 {total_seconds:.1f}s，原版已备份为 {backup_path.name}）' if message else (
            f'价格重刷完成（总耗时 {total_seconds:.1f}s，原版已备份为 {backup_path.name}）'
        )
        queue.finish_post_action(
            task['id'], 'refresh_price', run_id, 'completed', summary_text,
            action='价格重刷已完成', backup_name=backup_path.name,
            stats=final_stats,
        )
        return {
            'ok': True,
            'message': summary_text,
            'backup_name': backup_path.name,
            'updated_file': salary_path.name,
            'stats': final_stats,
            'logs': logs,
        }
    except HTTPException:
        raise
    except Exception as exc:
        code, err_msg = _format_post_action_error(exc, salary_path)
        queue.finish_post_action(
            task['id'], 'refresh_price', run_id, 'error', err_msg,
            action='目标工资表被占用' if code == 409 else '价格重刷失败',
            log_text=f'回写失败：{err_msg}', log_level='ERROR',
        )
        raise HTTPException(code, err_msg) from None
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@router.post('/{key}/exclude-problems')
async def exclude_payroll_problems(
    key: str,
    request: Request,
):
    user = require_permission(request, 'payroll', allow_multipart=True)
    from payroll_inputs import workspace
    from tasks import run_remove_problem_orders_gen

    wid, owner = workspace(request), user['owner']
    try:
        queue, task, folder, _state, store, task_key, salary_path = _resolve_completed_workbook(wid, owner, key)
    except SourceError as exc:
        raise HTTPException(409, str(exc)) from None

    content_type = (request.headers.get('content-type') or '').lower()
    if content_type.startswith('multipart/form-data'):
        form = await request.form()
        upload = form.get('file')
        if upload is None or not hasattr(upload, 'read'):
            raise HTTPException(400, '请上传业务提交的问题单剔除附件（.xlsx / .xls）')
        filename = Path(str(getattr(upload, 'filename', '') or '')).name
        if not filename:
            raise HTTPException(400, '请上传业务提交的问题单剔除附件（.xlsx / .xls）')
        suffix = Path(filename).suffix.lower()
        if suffix not in ('.xlsx', '.xls'):
            raise HTTPException(400, '问题单剔除附件仅支持 Excel（.xlsx / .xls）格式')
        chunks: list[bytes] = []
        total_size = 0
        while True:
            chunk = await upload.read(1024 * 1024)
            if not chunk:
                break
            total_size += len(chunk)
            if total_size > MAX_EXCLUDE_UPLOAD_BYTES:
                raise HTTPException(413, '问题单剔除附件超过 100MB 限制')
            chunks.append(chunk)
        content = b''.join(chunks)
    else:
        try:
            raw_json = await request.json()
            payload = ExcludeProblemsPayload(**raw_json)
        except Exception:
            raise HTTPException(400, '问题单剔除请求格式无效，请重新选择文件上传') from None
        filename = Path(str(payload.filename or '')).name
        if not filename:
            raise HTTPException(400, '请上传业务提交的问题单剔除附件（.xlsx / .xls）')
        suffix = Path(filename).suffix.lower()
        if suffix not in ('.xlsx', '.xls'):
            raise HTTPException(400, '问题单剔除附件仅支持 Excel（.xlsx / .xls）格式')
        try:
            content = base64.b64decode(payload.content_base64 or '', validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(400, '问题单剔除附件编码无效，请重新选择文件上传') from None
    if not content:
        raise HTTPException(400, '上传的问题单剔除附件为空')

    run_id = queue.start_post_action(
        task['id'],
        'exclude_problems',
        '正在解析问题单剔除附件…',
        attachment_name=filename,
        initial_log=f'开始执行问题单剔除（附件：{filename}）',
    )

    tmp_dir = Path(tempfile.mkdtemp(prefix='payroll_problem_exclude_'))
    try:
        try:
            _assert_workbook_writable(salary_path)
        except Exception as exc:
            code, err_msg = _format_post_action_error(exc, salary_path)
            queue.finish_post_action(
                task['id'], 'exclude_problems', run_id, 'error', err_msg,
                action='目标工资表被占用' if code == 409 else '工资表不可写',
                log_text=f'预检失败：{err_msg}', log_level='ERROR',
            )
            raise HTTPException(code, err_msg) from None

        problem_path = tmp_dir / f'problem_exclude{suffix}'
        problem_path.write_bytes(content)

        working_copy = tmp_dir / salary_path.name
        shutil.copy2(salary_path, working_copy)

        def _on_exclude_log(text: str, level: str) -> None:
            clean = text.lstrip('>-> ').strip()
            if clean:
                queue.update_post_action(task['id'], 'exclude_problems', run_id, log={'text': clean, 'level': level})

        def _on_exclude_progress(val: float, text: str) -> None:
            pct = 10 + int(round(val * 82))
            queue.update_post_action(
                task['id'], 'exclude_problems', run_id,
                progress=pct,
                action=text or '正在执行跨表匹配剔除…',
            )

        try:
            ok, message, logs, _stats = await _collect_sse_generator_in_thread(
                lambda: run_remove_problem_orders_gen(str(working_copy), str(problem_path)),
                on_log=_on_exclude_log,
                on_progress=_on_exclude_progress,
            )
        except Exception as exc:
            err_msg = str(exc) or '问题单剔除执行异常'
            queue.finish_post_action(
                task['id'], 'exclude_problems', run_id, 'error', err_msg,
                action='问题单剔除异常', log_text=f'剔除异常：{err_msg}', log_level='ERROR',
            )
            raise HTTPException(500, err_msg) from None

        if not ok:
            detail_msg = next(
                (entry['text'] for entry in reversed(logs) if entry.get('level') in ('ERROR', 'WARN')),
                message or '问题单剔除未完成',
            )
            queue.finish_post_action(
                task['id'], 'exclude_problems', run_id, 'error', detail_msg,
                action='问题单剔除未完成', log_text=f'剔除未完成：{detail_msg}', log_level='ERROR',
            )
            raise HTTPException(400, detail_msg)

        queue.update_post_action(task['id'], 'exclude_problems', run_id, progress=95, action='正在备份原成品并回写工资表…')
        backup_path = _backup_workbook(folder, salary_path, 'exclude')
        shutil.copy2(working_copy, salary_path)
        _sync_delivery_artifact(store, task_key, salary_path)

        matched_line = next(
            (entry['text'].lstrip('>-> ').strip() for entry in reversed(logs) if '剔除完成' in entry.get('text', '')),
            '问题单剔除已完成',
        )
        summary_text = f'{matched_line}（附件：{filename}，上一版已备份为 {backup_path.name}）'
        queue.finish_post_action(
            task['id'], 'exclude_problems', run_id, 'completed', summary_text,
            action='问题单剔除已完成', backup_name=backup_path.name,
            log_text=summary_text, log_level='SUCCESS',
        )
        return {
            'ok': True,
            'message': summary_text,
            'backup_name': backup_path.name,
            'updated_file': salary_path.name,
            'logs': logs,
        }
    except HTTPException:
        raise
    except Exception as exc:
        code, err_msg = _format_post_action_error(exc, salary_path)
        queue.finish_post_action(
            task['id'], 'exclude_problems', run_id, 'error', err_msg,
            action='目标工资表被占用' if code == 409 else '问题单剔除失败',
            log_text=f'回写失败：{err_msg}', log_level='ERROR',
        )
        raise HTTPException(code, err_msg) from None
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
