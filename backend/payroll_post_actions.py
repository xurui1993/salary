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


def _sync_delivery_artifact(store, task_key: str, target_path: Path) -> None:
    new_hash = file_digest(target_path)
    new_bytes = target_path.stat().st_size
    resolved = str(target_path.resolve())
    with store.db() as db:
        updated = db.execute(
            'UPDATE artifacts SET sha256 = ?, bytes = ? WHERE task_key = ? AND path = ?',
            (new_hash, new_bytes, task_key, str(target_path)),
        ).rowcount
        if not updated:
            db.execute(
                'UPDATE artifacts SET sha256 = ?, bytes = ? WHERE task_key = ? AND path = ?',
                (new_hash, new_bytes, task_key, resolved),
            )


async def _collect_sse_generator(gen, on_log=None) -> tuple[bool, str, list[dict]]:
    logs: list[dict] = []
    ok = False
    message = ''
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
        elif etype == 'finish':
            ok = evt.get('status') == 'success'
            message = str(evt.get('result_msg') or ('操作完成' if ok else '操作未完成'))
    return ok, message, logs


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
    if not city:
        raise SourceError('批次缺少城市信息，无法自动拉取新蓝橙兼职价格档案')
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
        city=city,
        months=months,
    )
    if downloaded is None or not Path(downloaded).is_file():
        raise SourceError(f'新蓝橙【{city}】{" / ".join(months)} 兼职价格档案暂无数据')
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

    def _append_log(text: str, level: str = 'INFO', action: str | None = None) -> None:
        clean = text.lstrip('>-> ').strip()
        if not clean:
            return
        if not clean.startswith('[兼职价格重刷]'):
            clean = f'[兼职价格重刷] {clean}'
        patch = {'current_action': action} if action else {}
        queue._update(task['id'], patch, {'text': clean, 'level': level})

    _append_log(f'开始自动拉取新蓝橙最新兼职价格档案（{city} · {months_label}）', 'INFO', '正在重刷兼职单价…')

    tmp_dir = Path(tempfile.mkdtemp(prefix='payroll_price_refresh_'))
    try:
        try:
            price_path = await asyncio.to_thread(_fetch_latest_mdr_price_file, plan, tmp_dir)
        except SourceAuthenticationRequired as exc:
            err_msg = str(exc) or '新蓝橙登录已失效，请先登录新蓝橙后再试'
            _append_log(f'拉取失败：{err_msg}', 'ERROR', '已完成（价格重刷需重新登录新蓝橙）')
            raise HTTPException(401, err_msg) from None
        except (BillCollectionError, SourceError) as exc:
            err_msg = str(exc)
            _append_log(f'拉取失败：{err_msg}', 'ERROR', '已完成（价格重刷失败）')
            raise HTTPException(409, err_msg) from None

        _append_log(f'已拉取新蓝橙最新兼职价格档案（{price_path.name}），开始比对并更新工资表', 'INFO')

        working_copy = tmp_dir / salary_path.name
        shutil.copy2(salary_path, working_copy)

        def _on_gen_log(text: str, level: str) -> None:
            # 过滤掉纯进度冗余行，保留有业务价值的节点日志
            if any(k in text for k in ('解析成功', '单价更新完成', '[错误]')):
                _append_log(text, level)

        ok, message, logs = await _collect_sse_generator(
            run_raise_price_gen(str(working_copy), str(price_path)),
            on_log=_on_gen_log,
        )
        if not ok:
            err_msg = message or '兼职价格重刷未完成，请检查价格档案与工资表结构'
            _append_log(f'重刷未完成：{err_msg}', 'ERROR', '已完成（价格重刷失败）')
            raise HTTPException(400, err_msg)

        backup_path = _backup_workbook(folder, salary_path, 'price')
        shutil.copy2(working_copy, salary_path)
        _sync_delivery_artifact(store, task_key, salary_path)

        summary_text = f'[兼职价格重刷] 已自动拉取新蓝橙最新兼职价格档案并更新成品（上一版已备份为 {backup_path.name}）'
        queue._update(task['id'], {'current_action': '已完成（已重刷兼职单价）'}, {'text': summary_text, 'level': 'SUCCESS'})
        return {
            'ok': True,
            'message': summary_text,
            'backup_name': backup_path.name,
            'updated_file': salary_path.name,
            'logs': logs,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@router.post('/{key}/exclude-problems')
async def exclude_payroll_problems(
    key: str,
    payload: ExcludeProblemsPayload,
    request: Request,
):
    require_permission(request, 'payroll')
    from payroll_queue import identity
    from tasks import run_remove_problem_orders_gen

    wid, owner = identity(request)
    try:
        queue, task, folder, _state, store, task_key, salary_path = _resolve_completed_workbook(wid, owner, key)
    except SourceError as exc:
        raise HTTPException(409, str(exc)) from None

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

    tmp_dir = Path(tempfile.mkdtemp(prefix='payroll_problem_exclude_'))
    try:
        problem_path = tmp_dir / f'problem_exclude{suffix}'
        problem_path.write_bytes(content)

        working_copy = tmp_dir / salary_path.name
        shutil.copy2(salary_path, working_copy)

        ok, message, logs = await _collect_sse_generator(
            run_remove_problem_orders_gen(str(working_copy), str(problem_path))
        )
        if not ok:
            detail_msg = next(
                (entry['text'] for entry in reversed(logs) if entry.get('level') in ('ERROR', 'WARN')),
                message or '问题单剔除未完成',
            )
            raise HTTPException(400, detail_msg)

        backup_path = _backup_workbook(folder, salary_path, 'exclude')
        shutil.copy2(working_copy, salary_path)
        _sync_delivery_artifact(store, task_key, salary_path)

        matched_line = next(
            (entry['text'] for entry in reversed(logs) if '剔除完成' in entry.get('text', '')),
            '问题单剔除已完成',
        )
        summary_text = f'[问题单剔除] {matched_line}（附件：{filename}，上一版已备份为 {backup_path.name}）'
        queue._update(task['id'], {'current_action': '已完成（已执行问题单剔除）'}, {'text': summary_text, 'level': 'INFO'})
        return {
            'ok': True,
            'message': summary_text,
            'backup_name': backup_path.name,
            'updated_file': salary_path.name,
            'logs': logs,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
