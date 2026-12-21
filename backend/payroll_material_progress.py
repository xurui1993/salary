"""Display-only download progress. It never grants payroll readiness."""
PHASES = {'queued':'排队中','preparing':'准备中','waiting_collection':'等待采集资源','waiting_login':'等待平台登录',
          'waiting_manual':'等待平台验证','submitting':'提交导出','waiting_export':'等待平台生成文件',
          'downloading':'正在下载','validating':'校验文件','generating':'生成支付绑定','publishing':'保存文件',
          'completed':'文件已下载','failed':'获取失败','cancelled':'已停止'}


def _format_duration_brief(seconds):
    if seconds is None:
        return ''
    try:
        val = float(seconds)
    except (TypeError, ValueError):
        return ''
    if val < 0:
        return ''
    if val < 60:
        return f'{val:.1f}s'
    mins = int(val // 60)
    secs = int(round(val % 60))
    return f'{mins}分{secs}秒'


def material_log_changes(materials, previous):
    """Emit terminal material transitions only (completed/failed/cancelled), avoiding intermediate noise."""
    current = {}
    messages = []
    for row in materials:
        for group in row['groups']:
            key = (row['key'], group['scope'])
            status = group['status']
            current[key] = status
            if previous.get(key) == status:
                continue
            if status == 'success':
                files = group.get('files') or []
                dur = _format_duration_brief(group.get('elapsed_seconds') if group.get('elapsed_seconds') is not None else row.get('elapsed_seconds'))
                parts = []
                if files:
                    parts.append(f'{len(files)} 个文件')
                if dur:
                    parts.append(f'耗时 {dur}')
                suffix = f"（{'，'.join(parts)}）" if parts else ''
                messages.append(f"[资料完成] {row['label']}{suffix}")
            elif status in ('error', 'interrupted'):
                err = str(group.get('error') or row.get('detail') or '获取失败').strip()
                messages.append(f"[资料失败] {row['label']}：{err}")
            elif status == 'omitted':
                detail = str(group.get('detail') or row.get('detail') or '未参与本次核算').strip()
                messages.append(f"[资料跳过] {row['label']}：{detail}")
            elif status == 'cancelled':
                messages.append(f"[资料停止] {row['label']}")
    return messages, current


DATASET_TO_ITEM = {
    'lcmdr_part_price': 'lanorange_part_price',
    'rider_daily': 'delivery_fee',
    'rider_order_detail': 'rider_orders',
    'baize_employees': 'payment_binding',
}


def _item_recorded_files(value):
    names = []
    if not isinstance(value, dict):
        return names
    raw_files = value.get('files')
    if isinstance(raw_files, list):
        for entry in raw_files:
            name = entry.get('file') if isinstance(entry, dict) else entry
            if name:
                names.append(str(name))
    if value.get('file'):
        names.append(str(value['file']))
    return list(dict.fromkeys(names))


def material_progress(state, runs):
    from download_service import GENERATOR_DEPENDENCIES
    latest = {}
    grouped_pairs = {}
    for run in runs:
        scope = state.get('job_scopes', {}).get(run['id'], 'normal')
        for item in run['items']:
            mapped = DATASET_TO_ITEM.get(item['dataset'], item['dataset'])
            latest[(scope, mapped)] = (run, item)
            slice_key = (
                item.get('dataset'),
                item.get('city', ''),
                item.get('start', ''),
                item.get('end', ''),
            )
            grouped_pairs.setdefault((scope, mapped), {})[slice_key] = (run, item)
    result = []
    relaxed=state.get('input_policy')=='readable_delivery_v1'
    for kind, value in state['items'].items():
        scopes = ['normal']
        if relaxed:scopes=list(dict.fromkeys(scope for scope,dataset in latest if dataset==kind)) or ['normal']
        elif state.get('include_separation') and kind != 'lanorange_part_price': scopes += state.get('separation_agencies', [])
        groups = []
        for scope in scopes:
            pair_map = grouped_pairs.get((scope, kind))
            if not pair_map: continue
            entries = list(pair_map.values())
            run, item = entries[-1]
            sub_statuses = [e_item['status'] for _, e_item in entries]
            if any(s in ('error', 'interrupted') for s in sub_statuses):
                status = next(s for s in sub_statuses if s in ('error', 'interrupted'))
            elif any(s == 'waiting_login' for s in sub_statuses):
                status = 'waiting_login'
            elif any(s == 'running' for s in sub_statuses):
                status = 'running'
            elif all(s == 'success' for s in sub_statuses):
                status = 'success'
            elif any(s == 'cancelled' for s in sub_statuses):
                status = 'cancelled'
            else:
                status = item['status']
            phase = 'queued' if status == 'queued' else item.get('phase') or run.get('phase') or status
            detail = PHASES.get(phase, '正在处理' if status=='running' else '待下载')
            sources = ('rider_detail','receive_account','rider_info','baize_employees') if kind=='payment_binding' else GENERATOR_DEPENDENCIES.get(kind, [])
            dependencies = [latest.get((scope, source)) for source in sources]
            waiting = [entry for entry in dependencies if entry and entry[1]['status']=='waiting_login']
            running = [entry for entry in dependencies if entry and entry[1]['status']=='running']
            if status=='queued' and (waiting or running):
                status = 'waiting_login' if waiting else 'preparing'
                detail = '等待来源平台登录' if waiting else '正在准备关联来源资料'
            if status=='queued' and run.get('status')=='waiting_login':
                status='waiting_login';detail='等待来源平台登录'
            sub_elapsed = [e_item.get('elapsed_seconds') for _, e_item in entries if isinstance(e_item.get('elapsed_seconds'), (int, float))]
            item_elapsed = round(sum(sub_elapsed), 2) if sub_elapsed else None
            seen_runs = set()
            group_files = []
            group_bytes = 0
            for e_run, e_item in entries:
                rid = e_run.get('id')
                ds_candidates = {kind, e_item.get('dataset')}
                if (rid, e_item.get('dataset')) in seen_runs:
                    continue
                seen_runs.add((rid, e_item.get('dataset')))
                for f in e_run.get('files', []):
                    if f.get('dataset') in ds_candidates and not f.get('artifact_role') and f.get('name'):
                        group_files.append(f['name'])
                        if isinstance(f.get('bytes'), (int, float)) and f['bytes'] > 0:
                            group_bytes += int(f['bytes'])
            group_files = list(dict.fromkeys(group_files))
            group_err = next((e_item.get('error', '') for _, e_item in entries if e_item.get('error')), '')
            groups.append({'scope':scope,'label':'普通资料' if scope=='normal' else '取分离资料','status':status,'detail':detail,
                           'error':group_err,'elapsed_seconds':item_elapsed,
                           'files':group_files,'file_bytes':group_bytes or None})
        statuses = [g['status'] for g in groups]
        elapsed_values = [g['elapsed_seconds'] for g in groups if isinstance(g.get('elapsed_seconds'), (int, float))]
        row_elapsed = round(sum(elapsed_values), 2) if elapsed_values else None
        bytes_values = [g['file_bytes'] for g in groups if isinstance(g.get('file_bytes'), (int, float)) and g['file_bytes'] > 0]
        row_bytes = int(value['bytes']) if isinstance(value.get('bytes'), (int, float)) and value['bytes'] > 0 else (int(sum(bytes_values)) if bytes_values else None)
        if not any(g.get('files') for g in groups):
            recorded_files = _item_recorded_files(value)
            if recorded_files:
                if groups:
                    groups[0]['files'] = recorded_files
                else:
                    groups = [{'scope':'normal','label':'普通资料','status':'success' if value.get('status')=='ready' else value.get('status','pending'),
                               'detail':'','error':value.get('error',''),'elapsed_seconds':None,'files':recorded_files}]
        verified = value['status']=='ready'
        if verified: status='ready';detail='已下载并校验'
        elif value['status']=='omitted': status='omitted';detail=value.get('note') or '原批次未提供'
        elif value['status']=='failed' or any(s in ('error','interrupted') for s in statuses):status='failed';detail=value.get('error') or next((g['error'] for g in groups if g['error']),'获取未完成')
        elif len(groups)==len(scopes) and all(s=='success' for s in statuses):status='validating';detail='文件已下载，等待本批次校验'
        elif 'waiting_login' in statuses:status='waiting_login';detail=next((g['detail'] for g in groups if g['status']=='waiting_login'), '等待平台验证，完成后继续')
        elif any(s in ('running','preparing') for s in statuses):status='running';detail=next(g['detail'] for g in groups if g['status'] in ('running','preparing'))
        elif any(s=='cancelled' for s in statuses) or state['status'] in ('cancelled','stopping'):status='cancelled';detail='已停止，已有文件保留'
        else:status='pending';detail='等待下载'
        completed=sum(s=='success' for s in statuses)
        if relaxed:
            if status=='ready':detail='本次可用资料已读取'
            elif status=='validating':detail='正在整理资料'
            elif value.get('status')=='unavailable':
                status='failed';detail=value.get('note') or detail+'；获取失败'
            elif status in ('failed','omitted'):
                status='omitted';detail=value.get('note') or detail+'；未参与本次核算'
            group_status='success' if completed==len(scopes) else 'waiting_login' if status=='waiting_login' else 'running' if status in ('running','validating') else 'error' if status=='failed' else 'omitted' if status=='omitted' else 'queued'
            scope_label='统一资料'
            if state.get('download_scope')=='single_selection':
                if 'exclude_separation' in state:
                    scope_label='普通站点（排除取分离）' if state['exclude_separation'] else '全部站点'
                else:
                    scope_label='取分离站点' if state.get('only_separation') else '普通站点'
            merged_err = next((g['error'] for g in groups if g.get('error')), '')
            groups=[{'scope':'all','label':scope_label,'status':group_status,'detail':detail,'error':merged_err,'elapsed_seconds':row_elapsed,'files':list(dict.fromkeys(f for g in groups for f in g['files']))}]
            completed=int(completed==len(scopes));scopes=['all']
        result.append({'key':kind,'label':value['label'],'status':status,'detail':detail,'elapsed_seconds':row_elapsed,'file_bytes':row_bytes,'groups':groups,
                       'completed_groups':completed,'total_groups':len(scopes)})
    return result
