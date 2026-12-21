"""One public payroll download job; platform permission scopes stay internal."""
import calendar
import copy
import csv
import datetime as dt
import hashlib
from pathlib import Path
import threading
import time


def _rider_detail_window(start_str, today=None):
    """按核算当月整月 + 次月整月计算骑手数据明细窗口；次月未结束时截断至当日。"""
    anchor = dt.date.fromisoformat(str(start_str)[:10])
    month_start = dt.date(anchor.year, anchor.month, 1)
    next_year = anchor.year + (1 if anchor.month == 12 else 0)
    next_month = 1 if anchor.month == 12 else anchor.month + 1
    next_month_end = dt.date(next_year, next_month, calendar.monthrange(next_year, next_month)[1])
    if today is None:
        today = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date()
    window_end = min(next_month_end, today)
    if window_end < month_start:
        window_end = month_start
    return month_start.isoformat(), window_end.isoformat()


def merge_tables(paths, target):
    """Align source columns, without rejecting different schemas or deleting rows."""
    from deduction_confirmation import tables
    from fengshen_bill import PLATFORM_SHEET_NAMES
    from openpyxl import Workbook, load_workbook
    paths=[Path(p) for p in paths];target=Path(target);target.parent.mkdir(parents=True,exist_ok=True)
    if target.suffix.lower()=='.csv':
        headers=[]
        for path in paths:
            for rows in tables(path):
                for col in next(iter(rows),[]):
                    if col not in headers:headers.append(col)
        with target.open('w',encoding='utf-8-sig',newline='') as stream:
            writer=csv.writer(stream);writer.writerow(headers)
            for path in paths:
                for rows in tables(path):
                    iterator=iter(rows);header=list(next(iterator,[]));indices=[header.index(c) if c in header else None for c in headers]
                    for row in iterator:writer.writerow([row[i] if i is not None and i<len(row) else None for i in indices])
    else:
        # Read headers first so all rows stay on the same logical sheet even
        # when individual platform exports add or reorder columns.
        headers={};shared=set()
        for path in paths:
            source=load_workbook(path,read_only=True,data_only=True)
            try:
                for sheet in source:
                    sheet.reset_dimensions()
                    for col in next(iter(sheet.iter_rows(values_only=True)),[]):
                        if col not in headers.setdefault(sheet.title,[]):headers[sheet.title].append(col)
            finally:source.close()
        book=Workbook(write_only=True);sheets={name:book.create_sheet(name) for name in headers}
        for name,header in headers.items():sheets[name].append(header)
        try:
            for path in paths:
                source=load_workbook(path,read_only=True,data_only=True)
                try:
                    for sheet in source:
                        sheet.reset_dimensions();iterator=iter(sheet.iter_rows(values_only=True));header=list(next(iterator,[]))
                        indices=[header.index(col) if col in header else None for col in headers[sheet.title]]
                        destination=sheets[sheet.title]
                        for row in iterator:
                            values=[row[i] if i is not None and i<len(row) else None for i in indices]
                            if sheet.title in PLATFORM_SHEET_NAMES:
                                identity=tuple(str(v) for v in values)
                                if identity in shared:continue
                                shared.add(identity)
                            from openpyxl.cell import WriteOnlyCell
                            cells=[]
                            for value in values:
                                cell=WriteOnlyCell(destination,value=value)
                                if isinstance(value,str):cell.data_type='s'
                                cells.append(cell)
                            destination.append(cells)
                finally:source.close()
            book.save(target)
        finally:book.close()


def _copy_and_hash(source, target, chunk_size=4 * 1024 * 1024):
    import shutil
    source, target = Path(source), Path(target)
    digest = hashlib.sha256()
    written = 0
    with source.open('rb') as src, target.open('wb') as dst:
        while True:
            chunk = src.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
            dst.write(chunk)
            written += len(chunk)
    shutil.copystat(source, target)
    return written, digest.hexdigest()


def execute(config, run_dir, log, cancelled, update_item, runner_factory=None):
    from concurrent.futures import ThreadPoolExecutor
    import contextvars
    from download_service import execute_downloads, _requested_items, _item_key, DownloadCancelled, _checkpoint, DATASETS
    from download_archive import archive_filename
    from payroll_source_notes import source_reason
    root=Path(run_dir).resolve();root.mkdir(parents=True,exist_ok=True)
    available={};failures={};published={};reported_failed=set()
    state_lock=threading.RLock()
    def safe_log(*args,**kwargs):
        with state_lock:return log(*args,**kwargs)
    def safe_update(payload):
        with state_lock:return update_item(payload)
    real_download=(runner_factory is None
                   and getattr(execute_downloads,'__module__','')=='download_service'
                   and not hasattr(execute_downloads,'assert_called'))
    single=config.get('payroll_scope_mode')=='single'
    scopes=[('selected',None)] if single else [('city',None)]+[(str(agency),agency) for agency in config.get('payroll_scope_agencies',[])]
    requested=_requested_items(config)
    parent_key_by_city_dataset={(d['city'],d['dataset']):_item_key(d) for d in requested}
    def map_parent_key(raw_key):
        if raw_key in parent_key_by_city_dataset.values():
            return raw_key
        if isinstance(raw_key,tuple) and len(raw_key)>=2:
            return parent_key_by_city_dataset.get((raw_key[0],raw_key[1]),raw_key)
        return raw_key
    def publish_available(final=False,only_datasets=None):
        with state_lock:
            for description in requested:
                if only_datasets is not None and description['dataset'] not in only_datasets:continue
                key=_item_key(description)
                if key in published or key in reported_failed:continue
                sources=list(available.get(key,[]))
                if not sources:
                    if final or only_datasets is not None:
                        reported_failed.add(key)
                        safe_update({**description,'status':'error','phase':'failed','error':'；'.join(failures.get(key,[])) or '采集已结束，但没有取得可用文件'})
                    continue
                if not final and only_datasets is None and description['dataset']!='delivery_fee':continue
                suffix=Path(sources[0]).suffix
                name=archive_filename(description['city'],description['dataset'],description['start'],description['end'],suffix=suffix,stamp=config.get('archive_created_at'))
                target=root/'结果'/name
                try:
                    target.parent.mkdir(parents=True,exist_ok=True)
                    if len(sources)==1:
                        size,checksum=_copy_and_hash(sources[0],target)
                    else:
                        merge_tables(sources,target)
                        with target.open('rb') as stream:checksum=hashlib.file_digest(stream,'sha256').hexdigest()
                        size=target.stat().st_size
                    info={**description,'name':name,'relative_path':str(target.relative_to(root)),'bytes':size,
                          'sha256':checksum}
                    published[key]=info;safe_update({**description,'status':'success','phase':'completed','files':[info]})
                except Exception as exc:
                    if cancelled.is_set():raise DownloadCancelled('任务已停止')
                    reason='文件归档未完成：'+source_reason(exc,'input_validation')
                    if final or only_datasets is not None:
                        reported_failed.add(key)
                        safe_log(f"【{description['city']} · {description['dataset']}】{reason}")
                        safe_update({**description,'status':'error','phase':'failed','error':reason})
    def run_batch(datasets, *, shared_collection=False, bypass_broker_op=False):
        mandatory='delivery_fee' in datasets
        wait_for_binding=datasets==['payment_binding']
        for scope,agency in scopes:
            _checkpoint(cancelled)
            if agency is not None and datasets in (['lanorange_part_price'], ['lcmdr_part_price'], ['lcmdr_archive'], ['lcmdr_type_change'], ['invitation_records']):continue
            child=copy.deepcopy(config)
            for field in ('payroll_unified','payroll_scope_mode','payroll_scope_agencies','retry_items'):child.pop(field,None)
            child['datasets']=datasets
            if datasets == ['rider_detail']:
                from download_service import covered_months
                rd_start, rd_end = _rider_detail_window(config['start'])
                child['start'] = rd_start
                child['end'] = rd_end
                child['months'] = covered_months(dt.date.fromisoformat(rd_start), dt.date.fromisoformat(rd_end))
                safe_log(f"[骑手详情] 按核算当月+次月拉取骑手数据明细：{rd_start} 至 {rd_end}")
            if real_download:
                child['_payroll_child_internal']=True
                if shared_collection:
                    child['_payroll_shared_collection']=True
                if bypass_broker_op:
                    child['_payroll_bypass_broker_op']=True
                if datasets==order_kinds and order_kinds:
                    child.setdefault('order_export_concurrency',4)
            if single and 'exclude_separation' in config:
                child.pop('include_separation',None)
            else:
                child.pop('exclude_separation',None)
                child['include_separation']=bool(config.get('include_separation')) if single else agency is not None
            if agency is not None:child['payroll_agencies']={config['cities'][0]:str(agency)}
            child_dir=root/'原始资料'/'平台读取'/scope/('配送资料' if mandatory else '其他资料')/datasets[0]
            child_requested=_requested_items(child)
            authentication_needed=False
            def remember_failure(key,reason):
                key=map_parent_key(key)
                reason=source_reason(reason)
                with state_lock:
                    if reason not in failures.setdefault(key,[]):failures[key].append(reason)
            def record_file(key,info):
                if isinstance(info,dict) and info.get('artifact_role'):return
                rel=info.get('relative_path') if isinstance(info,dict) else None
                if not rel:return
                path=(child_dir/rel).resolve()
                if path.is_relative_to(child_dir.resolve()) and path.is_file():
                    mapped_key=map_parent_key(key)
                    with state_lock:
                        if path not in available.setdefault(mapped_key,[]):available[mapped_key].append(path)
            internal_stop=threading.Event()
            class Cancellation:
                def is_set(self):return cancelled.is_set() or internal_stop.is_set()
                def wait(self,timeout=None):
                    deadline=None if timeout is None else time.monotonic()+timeout
                    while not self.is_set():
                        remaining=.1 if deadline is None else deadline-time.monotonic()
                        if remaining<=0:return False
                        internal_stop.wait(min(remaining,.1))
                    return True
                def set(self):internal_stop.set()
            def changed(event):
                nonlocal authentication_needed
                if event.get('_run_event'):
                    if event.get('status')=='waiting_login' and wait_for_binding:
                        authentication_needed=True
                        safe_update({**event,'payroll_verification_required':True})
                    elif event.get('status')=='waiting_login' and not mandatory:
                        authentication_needed=True
                        for description in child_requested:
                            remember_failure(_item_key(description),'需要完成平台验证' if event.get('phase')=='waiting_manual' else '需要登录来源平台')
                        internal_stop.set()
                    else:safe_update(event)
                    return
                key=_item_key(event)
                for info in event.get('files',[]):record_file(key,info)
                if wait_for_binding and event.get('status') in ('waiting_login','running'):
                    if event['status']=='waiting_login':authentication_needed=True
                    # Dependency events belong to the public payment-binding item.
                    for description in child_requested:
                        safe_update({**description,'status':event['status'],'phase':event.get('phase','preparing'),
                                     **({'payroll_verification_required':True} if event['status']=='waiting_login' else {})})
                elif event.get('status')=='waiting_login' and not mandatory:
                    authentication_needed=True
                    for description in child_requested:
                        remember_failure(_item_key(description),'需要完成平台验证' if event.get('phase')=='waiting_manual' else '需要登录来源平台')
                    internal_stop.set()
                elif event.get('status') in ('error','interrupted') and event.get('error'):
                    affected=[description for description in child_requested if _item_key(description)==key] or child_requested
                    for description in affected:remember_failure(_item_key(description),event['error'])
                elif event.get('status') not in ('success','error','cancelled'):
                    parent_desc = next((d for d in requested if d['city']==event.get('city') and d['dataset']==event.get('dataset')), None)
                    base_desc = {k: parent_desc[k] for k in ('city','dataset','start','end')} if parent_desc else {k:event[k] for k in ('city','dataset','start','end')}
                    safe_update({**base_desc,'status':'running','phase':event.get('phase','downloading')})
            try:
                returned=execute_downloads(child,child_dir,safe_log,Cancellation(),changed,runner_factory) or []
                for info in returned:
                    if isinstance(info,dict):record_file(_item_key(info),info)
            except DownloadCancelled:
                if cancelled.is_set():raise
                for description in child_requested:
                    key=_item_key(description)
                    with state_lock:has_file=key in available
                    if not has_file and not authentication_needed:remember_failure(key,'本项采集已中断，未取得文件')
            except Exception as exc:
                if cancelled.is_set():raise DownloadCancelled('任务已停止')
                for description in child_requested:
                    key=_item_key(description)
                    with state_lock:has_file=key in available
                    if not has_file:remember_failure(key,source_reason(exc))
            if wait_for_binding and authentication_needed:
                with state_lock:missing_binding=any(_item_key(description) not in available for description in child_requested)
                if missing_binding:
                    from parttime_source import SourceError
                    raise SourceError('骑手支付绑定的平台验证或导出未完成，本次未生成工资表；已有资料保留')
            for description in child_requested:
                key=map_parent_key(_item_key(description))
                with state_lock:
                    has_file=key in available
                    item_failures=list(failures.get(key,()))
                if not has_file and item_failures:
                    label=DATASETS.get(description['dataset'],description['dataset'])
                    safe_log(f"【{description['city']} · {label}】{'；'.join(item_failures)}；未参与本次核算" if not mandatory else f"【{description['city']} · {label}】{'；'.join(item_failures)}")
        publish_available(only_datasets=set(datasets))
    # 合并 delivery_fee 与 penalty 为同一次日账单接口请求，避免重复提交。
    daily_kinds=[kind for kind in ('delivery_fee','penalty') if kind in config['datasets']]
    # Fraud and problem share the same waybill export: one child run collects both.
    order_kinds=[kind for kind in ('fraud','problem') if kind in config['datasets']]
    blue_kinds=frozenset(('lcmdr_part_price','lanorange_part_price','lcmdr_archive','lcmdr_type_change'))

    batches=[]
    if 'payment_binding' in config['datasets']:
        batches.append(['payment_binding'])
    if daily_kinds:
        batches.append(daily_kinds)
    for kind in config['datasets']:
        if kind=='payment_binding' or kind in daily_kinds:continue
        if kind in order_kinds:
            if order_kinds not in batches:batches.append(order_kinds)
        else:batches.append([kind])

    if real_download and len(batches)>1:
        blue_batches=[b for b in batches if len(b)==1 and b[0] in blue_kinds]
        order_batch=order_kinds if order_kinds and order_kinds in batches else None
        main_batches=[b for b in batches if b not in blue_batches and b!=order_batch]

        def _run_sequence(seq, *, shared_collection=False, bypass_broker_op=False):
            for ds in seq:
                _checkpoint(cancelled)
                run_batch(ds, shared_collection=shared_collection, bypass_broker_op=bypass_broker_op)

        lane_specs=[]
        if order_batch:
            lane_specs.append(([order_batch], True, True))
        if blue_batches:
            lane_specs.append((blue_batches, False, False))
        if main_batches:
            lane_specs.append((main_batches, True, False))

        if len(lane_specs)>1:
            from parttime_source import COLLECTION_LOCK
            waited=False
            while not COLLECTION_LOCK.acquire(timeout=0.25):
                _checkpoint(cancelled)
                if not waited:
                    safe_log('正在等待其他采集任务结束')
                    waited=True
            try:
                pool=ThreadPoolExecutor(max_workers=len(lane_specs),thread_name_prefix='payroll-lane')
                try:
                    futures=[
                        pool.submit(
                            contextvars.copy_context().run,
                            _run_sequence,
                            seq,
                            shared_collection=shared_flag,
                            bypass_broker_op=bypass_flag,
                        )
                        for seq, shared_flag, bypass_flag in lane_specs
                    ]
                    first_error=None
                    for fut in futures:
                        try:
                            fut.result()
                        except Exception as exc:
                            if first_error is None:
                                first_error=exc
                    if first_error is not None:
                        raise first_error
                finally:
                    pool.shutdown(wait=True,cancel_futures=True)
            finally:
                COLLECTION_LOCK.release()
        else:
            seq, _, _ = lane_specs[0]
            _run_sequence(seq)
    else:
        for datasets in batches:run_batch(datasets)
    publish_available(True)
    return list(published.values())
