"""User-selected policy: readable template + delivery; other inputs are optional."""
import copy
from datetime import datetime, timezone
import os
from pathlib import Path
import shutil
from types import SimpleNamespace

from parttime_source import SourceError

POLICY='readable_delivery_v1'


def _link_or_copy(src,dst):
    dst=Path(dst)
    dst.parent.mkdir(parents=True,exist_ok=True)
    if dst.exists() or dst.is_symlink():
        dst.unlink()
    try:
        os.link(src,dst)
    except OSError:
        shutil.copy2(src,dst)


def _file_stat_sig(path):
    try:
        st=Path(path).stat()
        return [st.st_size,st.st_mtime_ns]
    except OSError:
        return None


def collect(folder,state,manager):
    from payroll_inputs import LABELS,validate_upload,save,readiness
    from parttime_source import clean_rider_bill
    from payroll_unified_download import merge_tables
    from payroll_source_notes import source_reason,input_note
    latest={}
    for job in state['jobs']:
        run=manager.get_run(state['download_owner'],job)
        scope=state.get('job_scopes',{}).get(job,'all')
        for item in run['items']:
            mapped='lanorange_part_price' if item['dataset']=='lcmdr_part_price' else item['dataset']
            if mapped in LABELS:latest[(scope,mapped)]=(job,run,item)
    for kind,old in list(state['items'].items()):
        # Files are staged under a dedicated directory so skipped/corrupt optional
        # sources cannot be rediscovered by the calculation engine's file scanner.
        destination=folder/'input'/'usable';destination.mkdir(parents=True,exist_ok=True)
        if old.get('status') == 'ready' and old.get('reused_backup'):
            continue
        if kind == 'payment_binding' and state.get('skip_baize') and old.get('status') == 'omitted':
            continue
        for obsolete in destination.glob(LABELS[kind]+'*'):
            if obsolete.is_file() and not obsolete.is_symlink():obsolete.unlink()
        parts=[];reasons=[]
        for (scope,dataset),(job,run,item) in latest.items():
            if dataset!=kind:continue
            if item.get('error'):reasons.append(source_reason(item['error']))
            for info in run.get('files',[]):
                if info.get('dataset') not in (kind, item.get('dataset')) or info.get('artifact_role'):continue
                try:
                    path,_=manager.get_file(state['download_owner'],job,info['id'],verify_integrity=False)
                    validate_upload(Path(path),kind,readability_only=True)
                    raw=folder/'evidence'/'available';raw.mkdir(parents=True,exist_ok=True)
                    part=raw/(kind+'_'+scope+'_'+info['id']+Path(path).suffix)
                    if kind=='rider_monthly':
                        part=part.with_suffix('.csv');clean_rider_bill(path,part,SimpleNamespace(**state['plan']))
                    else:_link_or_copy(path,part)
                    parts.append(part)
                except Exception as exc:
                    # No failure ledger/retry item is created for optional inputs.
                    reasons.append('文件无法读取：'+source_reason(exc,'input_validation'))
                    continue
        if parts:
            try:
                target=destination/((('UB骑手账单_cleaned_'+state['plan']['month']) if kind=='rider_monthly' else LABELS[kind])+parts[0].suffix)
                if len(parts)==1:
                    target.parent.mkdir(parents=True,exist_ok=True)
                    if target.exists():target.unlink()
                    try:os.link(parts[0],target)
                    except OSError:shutil.copy2(parts[0],target)
                else:
                    merge_tables(parts,target)
                state['items'][kind]={'label':old['label'],'status':'ready','file':str(target.relative_to(folder/'input')),'bytes':target.stat().st_size}
                continue
            except Exception as exc:reasons.append('资料整理失败：'+source_reason(exc,'input_validation'))
        note=input_note(reasons)
        mandatory_kind = kind == 'delivery_fee' or (state.get('mode') == 'fengshen' and kind == 'payment_binding' and not state.get('skip_baize'))
        state['items'][kind]={'label':old['label'],'status':'unavailable' if mandatory_kind else 'omitted',
                              'note':note}
        message=f"【{old['label']}】{note}"
        history=state.setdefault('execution_logs',[])
        if not any(entry.get('text')==message for entry in history):history.append({'text':message,'level':'WARN'})
        state['execution_logs']=history[-300:]
    # The template itself is copied into the calculation directory; the source
    # template and all downloaded originals remain untouched.
    template=folder/'input'/state['plan']['template']
    template_dest=destination/Path(state['plan']['template']).name
    shutil.copy2(template,template_dest)
    state['calculation_input']='usable'
    verified_sigs={}
    for vkey in ('delivery_fee','payment_binding'):
        vitem=state['items'].get(vkey) or {}
        if vitem.get('status')=='ready' and vitem.get('file'):
            sig=_file_stat_sig((folder/'input'/vitem['file']).resolve())
            if sig is not None:
                verified_sigs[vkey]=sig
    tpl_sig=_file_stat_sig(template_dest.resolve())
    if tpl_sig is not None:
        verified_sigs['template']=tpl_sig
    state['readability_verified']=verified_sigs
    readiness(state);save(folder,state)


def inputs(folder,state):
    from openpyxl import load_workbook
    from payroll_inputs import validate_upload
    root=(folder/'input'/state.get('calculation_input','')).resolve()
    base=(folder/'input').resolve()
    if not root.is_relative_to(base):raise SourceError('资料目录不可访问，本次任务结束')
    template=root/Path(state['plan']['template']).name
    verified_sigs=state.get('readability_verified') if isinstance(state.get('readability_verified'),dict) else {}
    try:
        if not (verified_sigs.get('template') and _file_stat_sig(template)==verified_sigs.get('template')):
            book=load_workbook(template,read_only=True);book.close()
        value=state['items']['delivery_fee']
        if value['status']!='ready':raise ValueError()
        path=(base/value['file']).resolve()
        if not path.is_relative_to(base):raise ValueError()
        if not (verified_sigs.get('delivery_fee') and _file_stat_sig(path)==verified_sigs.get('delivery_fee')):
            validate_upload(path,'delivery_fee',readability_only=True)
    except Exception:raise SourceError('模板或配送费无法读取，本次任务结束') from None
    if state.get('mode') == 'fengshen' and not state.get('skip_baize'):
        binding_item = state['items'].get('payment_binding') or {}
        if binding_item.get('status') != 'ready' or not binding_item.get('file'):
            reason = binding_item.get('note') or binding_item.get('error') or '实时抓取失败'
            raise SourceError(f'骑手支付绑定获取失败，核算已暂停：{reason}')
        binding_path = (base / binding_item['file']).resolve()
        if not binding_path.is_relative_to(base):
            raise SourceError('骑手支付绑定文件目录无效，核算已暂停')
        try:
            if not (verified_sigs.get('payment_binding') and _file_stat_sig(binding_path)==verified_sigs.get('payment_binding')):
                validate_upload(binding_path, 'payment_binding', readability_only=True)
        except Exception as exc:
            raise SourceError(f'骑手支付绑定无法读取，核算已暂停：{exc}') from None
    return root


def capture_rules(folder,state,root):
    from deduction_confirmation import affiliations,normalize,profile,DEFAULT_COLUMNS
    import problem_deductions
    from workbench import read_defaults,version
    from payroll_inputs import save
    if state.get('deductions',{}).get('rows'):
        return
    platform='fengshen'
    try:defaults=profile(platform,root)
    except SourceError:defaults={'entries':{},'cities':{}}
    try:legacy=read_defaults(root)['rows']
    except SourceError:legacy=[]
    names={}
    for path in [folder/'input'/state['plan']['template'],folder/'input'/state['items']['delivery_fee']['file']]:
        try:
            is_tpl = path.name==Path(state['plan']['template']).name
            for _,name,_,code in affiliations(path,True,'申请名单' if is_tpl else None,unique_only=not is_tpl):
                if name:names.setdefault(name,code)
        except SourceError:continue
    rows=[];sources=[];zero=[]
    city=state['plan']['city']
    configured_rules=defaults.get('problem_rules',{})
    city_rule_key=next((key for key,entry in defaults['cities'].items() if entry['row'].get('城市')==city),None)
    for name,code in names.items():
        station_rule_key=next((key for key,entry in defaults['entries'].items()
                               if entry['row'].get('城市')==city and
                               (code and str(entry['row'].get('团队ID',''))==code or normalize(entry['row'].get('团队名称'))==normalize(name))),None)
        sites=[e['row'] for e in defaults['entries'].values() if e['row'].get('城市')==city]
        candidates=[r for r in sites if code and str(r.get('团队ID',''))==code] or [r for r in sites if normalize(r.get('团队名称'))==normalize(name)]
        city_rules=[e['row'] for e in defaults['cities'].values() if e['row'].get('城市')==city]
        old=[r for r in legacy if r.get('城市')==city and ((code and str(r.get('团队ID',''))==code) or normalize(r.get('团队名称'))==normalize(name))]
        chosen=candidates or city_rules or old
        source='站点配置' if candidates else '城市配置' if city_rules else '历史配置' if old else '无配置按零扣款'
        row={**(copy.deepcopy(chosen[0]) if chosen else {}),'城市':city,'团队名称':name,'团队ID':code or (chosen[0].get('团队ID','') if chosen else '')}
        problem_rules=problem_deductions.effective_rules(
            configured_rules.get(city_rule_key,[]),configured_rules.get(station_rule_key,[]))
        if problem_rules:
            row.update({'问题单扣款':0,'问题单扣款_isKw':True,'_problemRules':problem_rules})
        for col in DEFAULT_COLUMNS:
            value=row.get(col)
            if value is None or value=='':row[col]=0
        if not chosen:zero.append(name)
        rows.append(row);sources.append({'station':{'name':name},'source':source,'row':row})
    if not rows:
        # A readable source with no rows still needs a legal rule container for
        # the unchanged engine; it does not create synthetic rider records.
        rows=[{'城市':city,'团队名称':'本次未匹配站点',**{c:0 for c in DEFAULT_COLUMNS}}]
    now=datetime.now(timezone.utc).isoformat()
    state['deductions']={'rows':rows,'version':version(rows),'scope':'batch','frozen':False}
    state['automatic_deductions']={'policy':POLICY,'zero_stations':zero,'sources':sources,'captured_at':now}
    state.pop('deduction_intent',None);state.pop('deduction_confirmation',None)
    save(folder,state)
