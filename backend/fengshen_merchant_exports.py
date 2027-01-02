"""Official current-merchant invitation snapshots and resumable attendance segments."""
import codecs,csv,datetime as dt,hashlib,json,os,re,shutil,stat,unicodedata,zipfile
from pathlib import Path
from decimal import Decimal
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from fengshen_bill import BillCollectionError,atomic_json
from fengshen_http import HttpTransportError,TEAMS_URL
from fengshen_auth import dpapi
from fengshen_orders import secure_file_url,SHANGHAI
from tabular_export_workbook import TabularWorkbook
from fengshen_merchant_protocol import INVITATIONS,ATTENDANCE,KINDS,MERCHANT,INVITE_AUTH,INVITE_TEAMS,INVITE_QUERY,INVITE_TEMPLATES,GRAY_URL,ATTENDANCE_EXPORT
from fengshen_invite_enrichment import (
    ENRICH_HEADERS,
    INVITATION_ENRICH_FILLS,
    OFFLINE_REFERRAL_HEADERS,
    OFFLINE_REFERRAL_SHEET_TITLE,
)
from fengshen_invite_progress import (
    INVITE_PROGRESS_EXTRA_FILLS,
    INVITE_PROGRESS_HEADERS,
    INVITE_PROGRESS_SHEET_TITLE,
    RIDER_DETAIL_EXTRA_FILLS,
    RIDER_DETAIL_HEADERS,
    RIDER_DETAIL_SHEET_TITLE,
)

# 邀请记录：统一 30 列（A-R 浅橙 + S-V 黄色奖励 + W-AD 浅蓝老新身份证与蓝橙 6 列）
# 线上拉新考核进度拆分为独立 25 列子表「拉新考核进度」，不影响 30 列主表结构
MAX_INVITE_STAGES=3
PAID_GIFT_STATUSES=frozenset({10,12})
INVITE_SETTLEMENT_LAG_DAYS=2
HEADERS=['城市','活动ID','邀请人ID','邀请人','新人ID','新人姓名','邀请站点','入职站点','邀请状态','邀请时间','入职时间','新人入职状态',
         '第1期活动时间','第2期活动时间','第3期活动时间',
         '第1期达成状态','第2期达成状态','第3期达成状态',
         '发放月份','达标期数','老骑手奖励金额','新骑手奖励金额',
         *ENRICH_HEADERS]
INVITE_STATUS={1:'进行中',2:'有效邀请',3:'无效邀请'};ENTRY_STATUS={0:'未入职',1:'已入职'}
GIFT_STATUS={0:'任务冲单中',1:'任务审核中',2:'无效邀请',3:'',4:'无效邀请',5:'无效邀请',6:'无效邀请',7:'无效邀请',8:'任务审核中',9:'无效邀请',10:'任务已打款',11:'无效邀请',12:'任务已打款',13:'进行中',14:'无效邀请'}
MAX_BYTES=200*1024*1024
WIDTH_SAMPLE_ROWS=500
INVITATION_HEADER_FILL='FCE6D5'
INVITATION_NEW_HEADER_FILL='FFFF00'
INVITATION_NEW_HEADER_START_COL=19  # 1-based: S1:V1 (发放月份、达标期数、老骑手奖励金额、新骑手奖励金额)
INVITATION_HIGHLIGHT_COLS=frozenset({19,20,21,22})
INVITATION_FREEZE_PANES='A2'
INVITATION_HEADER_HEIGHT=30
INVITATION_DATA_HEIGHT=20
INVITATION_BORDER_COLOR='FFD9D9D9'
INVITATION_NUMERIC_COLS=frozenset({18,20,21})    # 0-based indices for S(发放月份), U(老骑手奖励金额), V(新骑手奖励金额)
INVITATION_ID_NUMERIC_COLS=frozenset({1,2,4})    # 0-based indices for B(活动ID), C(邀请人ID), E(新人ID)
# 出勤明细成品列宽：逐列复刻用户确认的标准附件（原文件含合并区间7-8与13-16）。
ATTENDANCE_WIDTHS=[10.5,22,19,16.125,11.125,7.375,8,8,11.375,8,9.625,6.375,12.25,12.25,12.25,12.25,11.375]


def canonical(value):return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),default=str).encode()).hexdigest()
def checksum(path):
    with Path(path).open('rb') as stream:return hashlib.file_digest(stream,'sha256').hexdigest()
def number(value):
    if type(value) not in (str,int) or not re.fullmatch(r'\d{1,24}',str(value)):raise BillCollectionError('官方编号格式变化，未猜测范围')
    return str(value)
def load(path):
    path=Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size>8*1024*1024:raise BillCollectionError('分段回执不可用')
    return json.loads(path.read_text('utf8'))
def date_value(value):
    if isinstance(value,dt.datetime):return value.date()
    if isinstance(value,dt.date):return value
    if isinstance(value,(int,float)) and not isinstance(value,bool):
        if 20000<value<100000:return dt.date(1899,12,30)+dt.timedelta(days=int(value))
        return dt.datetime.fromtimestamp(value/1000 if value>100000000000 else value,SHANGHAI).date()
    match=re.match(r'^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})',str(value or ''))
    if not match:raise BillCollectionError('官方日期无法识别，未猜测归属日期')
    return dt.date(*(int(p) for p in match.groups()))
def display_time(value):
    if value in (None,'',0):return ''
    if type(value) in (int,float) or isinstance(value,str) and value.isdigit():
        value=float(value);return dt.datetime.fromtimestamp(value/1000 if value>100000000000 else value,SHANGHAI).strftime('%Y-%m-%d %H:%M:%S')
    parsed=dt.datetime.fromisoformat(str(value).replace('Z','+00:00'))
    return (parsed.astimezone(SHANGHAI) if parsed.tzinfo else parsed).strftime('%Y-%m-%d %H:%M:%S')
def label(value,labels):
    if value in (None,''):return ''
    try:return labels[int(value)]
    except (ValueError,KeyError,TypeError):return '未识别状态（'+str(value)+'）'
def identifier(value):
    if value in (None,''):return ''
    if isinstance(value,bool) or not isinstance(value,(str,int)):raise BillCollectionError('邀请记录编号类型变化，未猜测展示')
    return str(value)
def display_width(value):
    width=0
    for line in str('' if value is None else value).split('\n'):
        width=max(width,sum(2 if unicodedata.east_asian_width(ch) in 'WF' else 1 for ch in line))
    return width
def invitation_widths(rows):
    widths=[display_width(header) for header in HEADERS]
    for row in rows:
        for index,value in enumerate(row):
            widths[index]=max(widths[index],display_width(value))
    return [min(60,max(10,int(width*1.1)+3)) for width in widths]
_DUP_PAREN_NAME_RE=re.compile(r'^\s*([^\s(（]+?)\s*[(（]\s*\1\s*[)）]\s*$')
def clean_invited_name(value):
    text=str('' if value is None else value).strip()
    if not text:return ''
    match=_DUP_PAREN_NAME_RE.match(text)
    return match.group(1) if match else text
def _bonus_number(value):
    if value in (None,''):return None
    if isinstance(value,bool):return None
    try:return Decimal(str(value).strip())
    except Exception:return None
def _numeric_cell_value(value):
    num=_bonus_number(value)
    if num is None:return 0
    return int(num) if num==num.to_integral_value() else float(num)
def _ordered_rules(template):
    rules=(template or {}).get('rules') or []
    if not isinstance(rules,list):return []
    return sorted((r for r in rules if isinstance(r,dict)),key=lambda r:(int(r['grade']) if str(r.get('grade','')).isdigit() else 999))
def _match_rule_for_gift(gift, index, rules):
    if not rules:return None
    if gift.get('startDate') and gift.get('endDate'):
        try:
            days=(date_value(gift['endDate'])-date_value(gift['startDate'])).days+1
            by_days=[r for r in rules if r.get('effectiveDays') not in (None,'') and int(r['effectiveDays'])==days]
            if len(by_days)==1:return by_days[0]
        except Exception:pass
    return rules[index] if index<len(rules) else None
def _safe_excel_cell(value, col_index):
    if col_index in INVITATION_NUMERIC_COLS:
        return _numeric_cell_value(value)
    if col_index in INVITATION_ID_NUMERIC_COLS:
        text=str('' if value is None else value).strip()
        if text.isdigit() and len(text)<=15 and (len(text)==1 or not text.startswith('0')):
            return int(text)
        return text
    if value is None:return ''
    text=str(value)
    if text[:1] in ('=','+','@') or (text.startswith('-') and len(text)>1):
        try:float(text)
        except ValueError:return "'"+text
    return text
def write_invitation_workbook(target, rows, sheet_title='邀请记录', *, progress_rows=None, online_push_rows=None, rider_detail_rows=None, offline_rows=None):
    """Write 30-col invitation workbook via fast streaming OOXML, plus optional 拉新考核进度 / 风神线上拉线 / 骑手详情明细 / 线下内推 sheets."""
    from fengshen_excel_fast import StyledWorkbookWriter

    with StyledWorkbookWriter(Path(target)) as writer:
        writer.write_sheet(
            sheet_title,
            HEADERS,
            rows,
            highlight_cols=set(INVITATION_HIGHLIGHT_COLS),
            extra_fills=dict(INVITATION_ENRICH_FILLS),
            parse_dates=True,
            autofilter=True,
        )
        if progress_rows:
            writer.write_sheet(
                INVITE_PROGRESS_SHEET_TITLE,
                INVITE_PROGRESS_HEADERS,
                progress_rows,
                extra_fills=dict(INVITE_PROGRESS_EXTRA_FILLS),
                parse_dates=True,
                autofilter=True,
            )
        if online_push_rows:
            from fengshen_activity_trace import (
                ONLINE_PUSH_HEADERS,
                ONLINE_PUSH_HIGHLIGHT_COLS,
                ONLINE_PUSH_SHEET_TITLE,
            )

            writer.write_sheet(
                ONLINE_PUSH_SHEET_TITLE,
                ONLINE_PUSH_HEADERS,
                online_push_rows,
                highlight_cols=set(ONLINE_PUSH_HIGHLIGHT_COLS),
                parse_dates=True,
                autofilter=True,
            )
        if rider_detail_rows:
            writer.write_sheet(
                RIDER_DETAIL_SHEET_TITLE,
                RIDER_DETAIL_HEADERS,
                rider_detail_rows,
                extra_fills=dict(RIDER_DETAIL_EXTRA_FILLS),
                parse_dates=True,
                autofilter=True,
            )
        if offline_rows is not None:
            writer.write_sheet(
                OFFLINE_REFERRAL_SHEET_TITLE,
                OFFLINE_REFERRAL_HEADERS,
                offline_rows,
                parse_dates=True,
                autofilter=True,
            )


def _format_yymm(date_obj):
    return int(date_obj.strftime('%y%m'))


def _yymm_from_ym(ym: str) -> int:
    return int(ym[2:4] + ym[5:7])


def _safe_date_or_none(value):
    if value in (None, '', 0):
        return None
    try:
        return date_value(value)
    except Exception:
        return None


def _base_invitation_18(record, city=MERCHANT):
    gifts=record.get('itemVOList') or []
    if not isinstance(gifts,list) or any(not isinstance(g,dict) for g in gifts):raise BillCollectionError('新人礼列表结构变化')
    times=[];statuses=[]
    for idx in range(MAX_INVITE_STAGES):
        gift=gifts[idx] if idx<len(gifts) else None
        if gift is not None:
            time_text='至'.join([date_value(gift['startDate']).isoformat(),date_value(gift['endDate']).isoformat()]) if gift.get('startDate') and gift.get('endDate') else '-'
            statuses.append(label(gift.get('inviteStatus'),GIFT_STATUS))
            times.append(time_text)
        else:
            times.append('-');statuses.append('-')
    return [city,number(record['templateId']),identifier(record.get('invitingParticipantId')),
            record.get('invitingParticipantName') or '',identifier(record.get('invitedParticipantId')),
            clean_invited_name(record.get('invitedName')),
            record.get('teamName') or '',record.get('entryTeamName') or '-',
            label(record.get('inviteStatus'),INVITE_STATUS),display_time(record.get('inviteDate')),
            display_time(record.get('entryDate')),label(record.get('entryStatus'),ENTRY_STATUS),
            *times,*statuses]


def unqualified_invitation_row_for_month(record, city=MERCHANT, *, month_ym: str):
    """Return 1 unqualified 30-col row (`[YYMM, '未达标', 0, 0]`) if `record` has an unpaid stage
    whose T+2 expected settlement month equals `month_ym` (and no platform-paid stage in `month_ym`),
    or has no stage with a valid endDate and its inviteDate falls in `month_ym`. Otherwise None.
    """
    gifts = record.get('itemVOList') or []
    if not isinstance(gifts, list) or any(not isinstance(g, dict) for g in gifts):
        raise BillCollectionError('新人礼列表结构变化')
    any_stage_end = False
    unpaid_match = False
    for idx in range(MAX_INVITE_STAGES):
        gift = gifts[idx] if idx < len(gifts) else None
        if gift is None:
            continue
        end_d = _safe_date_or_none(gift.get('endDate'))
        if end_d is None:
            continue
        any_stage_end = True
        settle_ym = (end_d + dt.timedelta(days=INVITE_SETTLEMENT_LAG_DAYS)).strftime('%Y-%m')
        try:
            is_paid = int(gift.get('inviteStatus')) in PAID_GIFT_STATUSES
        except (TypeError, ValueError):
            is_paid = False
        if settle_ym == month_ym:
            if is_paid:
                return None
            unpaid_match = True
    if not unpaid_match and not any_stage_end:
        inv_d = _safe_date_or_none(record.get('inviteDate'))
        if inv_d is not None and inv_d.strftime('%Y-%m') == month_ym:
            unpaid_match = True
    if not unpaid_match:
        return None
    base = _base_invitation_18(record, city=city)
    return [*base, _yymm_from_ym(month_ym), '未达标', 0, 0, '', '', '', '', '', '', '', '']


def invitation_rows_for_record(record, city=MERCHANT, template=None, *, target_months=None):
    """Build 30-col invitation row(s) split by T+2 settlement month (`YYMM`).

    - `target_months=None` (全部月份): splits paid stages by settlement month (`endDate+2d -> YYMM`), 1 row per month;
      completely unqualified records emit 1 row with `YYMM` (stage 1 `endDate+2d`, fallback `inviteDate`),
      `达标期数='未达标'`, `老/新奖励金额=0`.
    - `target_months={'2026-12'}` (按月筛选): strictly keeps ONLY records belonging to `target_months`
      (paid stages in `target_months` OR unqualified stages whose T+2 falls in `target_months`, or no stage endDate
      with `inviteDate` in `target_months` -> `[YYMM, '未达标', 0, 0]`); drops all other-month records (`[]`).
    """
    base=_base_invitation_18(record,city=city)
    gifts=record.get('itemVOList') or []
    rules=_ordered_rules(template)
    by_month={}  # 'YYYY-MM' -> {'yymm': int, 'stages': list[int], 'inv': Decimal, 'ee': Decimal, 'missing': list[int]}
    first_stage_settle_d=None
    unpaid_yms=set()
    any_stage_end=False
    for idx in range(MAX_INVITE_STAGES):
        gift=gifts[idx] if idx<len(gifts) else None
        if gift is None:continue
        end_d=_safe_date_or_none(gift.get('endDate'))
        if end_d is None:continue
        any_stage_end=True
        settle_d=end_d+dt.timedelta(days=INVITE_SETTLEMENT_LAG_DAYS)
        if first_stage_settle_d is None:
            first_stage_settle_d=settle_d
        ym=settle_d.strftime('%Y-%m')
        try:is_paid=int(gift.get('inviteStatus')) in PAID_GIFT_STATUSES
        except (TypeError,ValueError):is_paid=False
        if not is_paid:
            unpaid_yms.add(ym)
            continue
        if target_months is not None and ym not in target_months:
            continue
        bucket=by_month.setdefault(ym,{'yymm':_format_yymm(settle_d),'stages':[],'inv':Decimal('0'),'ee':Decimal('0'),'missing':[]})
        bucket['stages'].append(idx+1)
        rule=_match_rule_for_gift(gift,idx,rules)
        inv_b=_bonus_number(rule.get('invitingBonus')) if rule else None
        ee_b=_bonus_number(rule.get('invitedBonus')) if rule else None
        if inv_b is None or ee_b is None:
            bucket['missing'].append(idx+1)
        else:
            bucket['inv']+=inv_b;bucket['ee']+=ee_b

    inv_d=_safe_date_or_none(record.get('inviteDate'))
    inv_ym=inv_d.strftime('%Y-%m') if inv_d is not None else None

    if target_months is None:
        if not by_month:
            unq_yymm=_format_yymm(first_stage_settle_d) if first_stage_settle_d is not None else (_format_yymm(inv_d) if inv_d is not None else '')
            return [[*base,unq_yymm,'未达标',0,0,'','','','','','','','']]
        out=[]
        for ym in sorted(by_month.keys()):
            b=by_month[ym]
            stage_text=f"第{'、'.join(str(s) for s in b['stages'])}期"
            if b['missing']:
                stage_text+=f"（第{'、'.join(str(s) for s in b['missing'])}期配置缺失）"
            out.append([*base,b['yymm'],stage_text,_numeric_cell_value(b['inv']),_numeric_cell_value(b['ee']),'','','','','','','',''])
        return out

    # Strict month-filtered mode (`target_months is not None`):
    matched_unq_yms={ym for ym in unpaid_yms if ym in target_months and ym not in by_month}
    if not any_stage_end and inv_ym is not None and inv_ym in target_months and inv_ym not in by_month:
        matched_unq_yms.add(inv_ym)
    all_matched_yms=sorted(set(by_month.keys()) | matched_unq_yms)
    if not all_matched_yms:
        return []
    out=[]
    for ym in all_matched_yms:
        if ym in by_month:
            b=by_month[ym]
            stage_text=f"第{'、'.join(str(s) for s in b['stages'])}期"
            if b['missing']:
                stage_text+=f"（第{'、'.join(str(s) for s in b['missing'])}期配置缺失）"
            out.append([*base,b['yymm'],stage_text,_numeric_cell_value(b['inv']),_numeric_cell_value(b['ee']),'','','','','','','',''])
        else:
            out.append([*base,_yymm_from_ym(ym),'未达标',0,0,'','','','','','','',''])
    return out


def invitation_row(record, city=MERCHANT, template=None):
    """Single-row helper (returns first 22-col row for record; A-R are always complete)."""
    return invitation_rows_for_record(record,city=city,template=template)[0]
def segments(start,end,gray_dates=(),days=7):
    first,last=dt.date.fromisoformat(start),dt.date.fromisoformat(end);breaks={date_value(d) for d in gray_dates};result=[]
    while first<=last:
        stop=min(last,first+dt.timedelta(days=days-1));next_break=min((d for d in breaks if first<d<=stop),default=None)
        if next_break:stop=next_break-dt.timedelta(days=1)
        result.append((first.isoformat(),stop.isoformat()));first=stop+dt.timedelta(days=1)
    return result
def receipt_line(scope,rows,result='已导出',message=''):
    period='全量记录（不按日期筛选）' if scope['kind']==INVITATIONS else scope.get('start','')+' 至 '+scope.get('end','')
    return {'business_id':scope['agency_id'],'city':scope.get('city',MERCHANT),'station':'全部可见站点','period':period,'version':'','status':'','row_count':rows,'result':result,'message':message}
def checked_file(path,proof):
    return path.is_file() and not path.is_symlink() and 0<path.stat().st_size<=MAX_BYTES and path.stat().st_size==proof.get('bytes') and checksum(path)==proof.get('sha256')
def source_key(city,kind):return kind if city==MERCHANT else city+'|'+kind
def source_directory(root,kind,city=MERCHANT):
    if kind not in KINDS:raise BillCollectionError('商家下载资料类型无效')
    from download_archive import archive_component
    return Path(root)/'merchant_sources'/kind if city==MERCHANT else Path(root)/'merchant_sources'/archive_component(city)/kind


def merchant_teams(payload,agency):
    rows=payload.get('result',{}).get('data')
    if not isinstance(rows,list) or any(not isinstance(row,dict) for row in rows):raise BillCollectionError('团队归属结构变化，未猜测全部范围')
    result={};seen=set()
    for row in rows:
        key=number(row.get('id'))
        if key in seen:raise BillCollectionError('团队编号重复')
        seen.add(key)
        if number(row.get('agencyId'))==agency:result[key]=str(row.get('team_name') or '')
    if not result:raise BillCollectionError('当前商家没有可核实的可见团队，未提交导出')
    return result


def recoverable_source(path,kind,start,end,city=MERCHANT):
    path=Path(path);scope=load(path/'scope.json')
    if scope.get('kind')!=kind or (kind==ATTENDANCE and (scope.get('start'),scope.get('end'))!=(start,end)):raise BillCollectionError('商家原始范围不符')
    if city!=MERCHANT and scope.get('city')!=city:raise BillCollectionError('原商家资料不属于所选城市，未复用其他城市分段')
    if kind==ATTENDANCE:
        plan=load(path/'plan.json')
        if plan.get('scope')!=scope or not isinstance(plan.get('teams'),dict) or not plan['teams'] or plan.get('segments')!=[list(v) for v in segments(start,end,plan.get('gray_dates',[]))]:raise BillCollectionError('分段计划与原始范围不符')
        for first,last in plan['segments']:
            folder=path/(first+'_'+last);file=folder/'source.bin';proof=folder/'download.json';sent=folder/'submission.json'
            expected={**scope,'start':first,'end':last,'teams':sorted(plan['teams'],key=int)}
            if proof.exists():
                metadata=load(proof)
                if metadata.get('scope')!=expected or not checked_file(file,metadata):raise BillCollectionError('已完成分段校验失败，未重新提交')
            elif sent.exists():
                receipt=load(sent)
                url_path=folder/'file-url.dpapi'
                if receipt.get('scope')!=expected or receipt.get('submission_state')!='submitted' or not url_path.is_file() or url_path.is_symlink() or url_path.stat().st_size>65536:raise BillCollectionError(f'{first}至{last}分段提交结果未知，不能重复导出')
    return path


def _source_tables(path,folder):
    path=Path(path)
    with path.open('rb') as stream:magic=stream.read(4)
    if magic==b'PK\x03\x04':
        with zipfile.ZipFile(path) as archive:
            if 'xl/workbook.xml' not in archive.namelist():
                entries=[v for v in archive.infolist() if not v.is_dir()]
                if not entries or len(entries)>1000 or sum(v.file_size for v in entries)>MAX_BYTES*3:raise BillCollectionError('出勤压缩包内容异常或过大')
                for index,entry in enumerate(entries):
                    if stat.S_ISLNK(entry.external_attr>>16) or entry.filename.replace('\\','/').startswith('/') or '..' in entry.filename.replace('\\','/').split('/') or ':' in entry.filename or Path(entry.filename).suffix.lower() not in ('.csv','.xlsx'):raise BillCollectionError('出勤压缩包包含未支持的条目')
                    target=folder/f'part-{index}';
                    with archive.open(entry) as source,target.open('wb') as output:shutil.copyfileobj(source,output)
                    yield from _source_tables(target,folder)
                return
        # Fast path: check XML for formulas (<f) and read via Rust fastexcel + polars (~45x faster than openpyxl read_only)
        has_formula_tag = False
        try:
            with zipfile.ZipFile(path) as zcheck:
                for zn in zcheck.namelist():
                    if zn.startswith('xl/worksheets/') and zn.endswith('.xml'):
                        zdata = zcheck.read(zn)
                        if b'<f>' in zdata or b'<f ' in zdata:
                            has_formula_tag = True
                            break
        except Exception:
            has_formula_tag = True
        if not has_formula_tag:
            try:
                import fastexcel
                excel = fastexcel.read_excel(str(path))
                for s_idx in range(len(excel.sheet_names)):
                    pl_df = excel.load_sheet(s_idx, header_row=None, dtypes='string').to_polars()
                    yield iter(pl_df.iter_rows())
                return
            except Exception:
                pass
        with path.open('rb') as stream:
            book=load_workbook(stream,read_only=True,data_only=False)
            try:
                for sheet in book:
                    sheet.reset_dimensions()
                    def rows():
                        for row in sheet:
                            if any(c.data_type=='f' for c in row):raise BillCollectionError('官方明细含公式，不能静默改写为缓存值')
                            yield [c.value for c in row]
                    yield rows()
            finally:book.close()
    else:
        with path.open('rb') as stream:sample=stream.read(65536)
        encoding=None
        for candidate in ('utf-8-sig','gb18030'):
            try:codecs.getincrementaldecoder(candidate)(errors='strict').decode(sample,final=False);encoding=candidate;break
            except UnicodeError:pass
        if not encoding:raise BillCollectionError('出勤文件编码无法识别')
        with path.open('r',encoding=encoding,newline='') as stream:yield csv.reader(stream)


_HOURS_PATTERN=re.compile(r'^\d{2}小时\d{2}分钟$')


def hours_value(value):
    text=str(value or '').strip()
    if not text:return None
    if not _HOURS_PATTERN.match(text):raise BillCollectionError(f'有效在线时长格式变化（{text[:20]}），未猜测小时值')
    hours,minutes=text.split('小时');minutes=minutes.replace('分钟','')
    return round(int(hours)+int(minutes)/60,2)


def _can_parallel_invite_http(client):
    try:
        import requests as _req
        return isinstance(getattr(client, 'session', None), _req.Session)
    except Exception:
        return False


def _parallel_invite_get_json(client, url, params_list, *, max_workers=10):
    """Concurrent read-only GET helper for zapdos.ele.me invite endpoints (thread-local cloned sessions)."""
    if not params_list:
        return []
    if len(params_list) == 1 or not _can_parallel_invite_http(client):
        return [client.request_json('GET', url, params=p) for p in params_list]
    import requests as _req
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from requests.adapters import HTTPAdapter

    base_cookies = client.session.cookies
    headers = {
        'Accept': 'application/json',
        'Origin': 'https://aero-rush.ele.me',
        'Referer': 'https://aero-rush.ele.me/team-invite/index.html',
    }
    timeout = getattr(client, 'timeout', (10, 30))
    local = threading.local()
    sessions = []
    lock = threading.Lock()

    def _get_session():
        s = getattr(local, 'session', None)
        if s is None:
            s = _req.Session()
            adapter = HTTPAdapter(pool_connections=max_workers + 2, pool_maxsize=max_workers + 2)
            s.mount('https://', adapter)
            s.cookies.update(base_cookies)
            local.session = s
            with lock:
                sessions.append(s)
        return s

    def _fetch_one(params):
        client.checkpoint()
        sess = _get_session()
        last_err = None
        for attempt in range(3):
            try:
                resp = sess.get(url, params=params, headers=headers, timeout=timeout, allow_redirects=False)
                if resp.status_code == 429:
                    client.cancelled.wait(2 ** (attempt + 1))
                    client.checkpoint()
                    continue
                if resp.status_code == 200:
                    return resp.json()
                # Fall back to main client for auth refresh or detailed error reporting
                return client.request_json('GET', url, params=params)
            except Exception as exc:
                last_err = exc
                if attempt == 2:
                    return client.request_json('GET', url, params=params)
        if last_err:
            raise last_err
        return client.request_json('GET', url, params=params)

    try:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(params_list)), thread_name_prefix='fs-inv') as pool:
            return list(pool.map(_fetch_one, params_list))
    finally:
        for s in sessions:
            try:
                s.close()
            except Exception:
                pass


def fetch_templates_concurrent(client, template_ids, *, shared_cache=None, max_workers=10):
    """Fetch INVITE_TEMPLATES concurrently (up to 10 workers), reusing shared_cache across cities."""
    cache = shared_cache if shared_cache is not None else {}
    missing = sorted({str(t).strip() for t in template_ids if str(t or '').strip().isdigit()} - set(cache.keys()))
    if not missing:
        return cache
    params_list = [{'activityType': 26, 'templateId': int(tid), 'pageNum': 1, 'pageSize': 20} for tid in missing]
    try:
        resps = _parallel_invite_get_json(client, INVITE_TEMPLATES, params_list, max_workers=max_workers)
    except Exception:
        resps = []
        for p in params_list:
            try:
                resps.append(client.request_json('GET', INVITE_TEMPLATES, params=p))
            except Exception:
                resps.append(None)
    for tid, resp in zip(missing, resps):
        matched = None
        values = (resp.get('data') or {}).get('value') if isinstance(resp, dict) else None
        if isinstance(values, list):
            matched = next((item for item in values if isinstance(item, dict) and str(item.get('templateId')) == tid), None)
            if matched is None and values and isinstance(values[0], dict):
                matched = values[0]
        cache[tid] = matched
    return cache


class MerchantCollector:
    def __init__(self,client,log=lambda value:None,crypt=dpapi,shared_templates=None,enrichment_ctx=None,activity_cache=None):
        self.client=client;self.log=log;self.crypt=crypt
        self.shared_templates=shared_templates if shared_templates is not None else {}
        self.enrichment_ctx=enrichment_ctx
        self.activity_cache=activity_cache
    def _check(self,scope):self.client.checkpoint();self.client.assert_city(scope['agency_id'])
    def collect(self,kind,raw,start,end,resume=None,*,city=MERCHANT,agency_id=None,all_months=True,months=None,include_separation=False):
        if kind not in KINDS:raise BillCollectionError('商家资料类型无效')
        raw=Path(raw);raw.mkdir(parents=True,exist_ok=True)
        if resume:
            source=recoverable_source(resume,kind,start,end,city)
            if source.resolve()!=raw.resolve():
                files=list(source.rglob('*'))
                if len(files)>5000 or sum(p.stat().st_size for p in files if p.is_file())>MAX_BYTES*4 or any(p.is_symlink() for p in files):raise BillCollectionError('原分段缓存异常')
                shutil.copytree(source,raw,dirs_exist_ok=True)
        if city!=MERCHANT:
            target=number(agency_id);self.client.select_city(target)
        identity=self.client.identity();agency=number(identity['agencyId']);scope={'kind':kind,'agency_id':agency,'start':start,'end':end}
        if kind==INVITATIONS:
            scope['all_months']=bool(all_months)
            if not all_months and months:
                scope['months']=list(months)
            if include_separation is not False:
                scope['include_separation']=include_separation
        if city!=MERCHANT:
            if agency!=target:raise BillCollectionError('当前风神商家与所选城市不一致，未提交导出')
            scope['city']=city
        if (raw/'scope.json').exists() and load(raw/'scope.json')!=scope:raise BillCollectionError('当前风神商家与原始分段范围不一致，未继续导出')
        atomic_json(raw/'scope.json',scope);self._check(scope)
        try:return self.invitations(raw,scope) if kind==INVITATIONS else self.attendance(raw,scope)
        except Exception as error:
            if kind==INVITATIONS or isinstance(error,HttpTransportError):raise
            receipts=list(raw.glob('*/submission.json'));state='not_submitted'
            for path in receipts:
                try:
                    if load(path).get('submission_state')!='submitted':state='unknown';break
                    state='submitted'
                except Exception:state='unknown';break
            message=str(error) if isinstance(error,BillCollectionError) else '出勤明细处理未完成，原分段已保留'
            raise HttpTransportError(message,'validating' if receipts else 'preparing',state) from None
    def invitations(self,raw,scope):
        self.client.request_json('GET',INVITE_AUTH)
        teams=self.client.request_json('GET',INVITE_TEAMS).get('data')
        if not isinstance(teams,list) or not teams:raise BillCollectionError('邀请页面未返回可见站点，未把未获取当成空数据')
        visible_ids=[number(t['id']) for t in teams]
        if len(set(visible_ids))!=len(visible_ids):raise BillCollectionError('邀请站点编号重复')
        current=merchant_teams(self.client.request_json('POST',TEAMS_URL,body={}),scope['agency_id'])
        ids=[key for key in visible_ids if key in current]
        if not ids:raise BillCollectionError('没有可核实属于当前商家的邀请站点，未扩大至其他商家')
        params={'activityType':26,'stationIds':json.dumps([int(v) for v in ids],separators=(',',':')),'pageSize':20}
        def _validate_page(resp):
            data=resp.get('data') if isinstance(resp,dict) else None
            if not isinstance(data,dict) or type(data.get('totalItems')) is not int or not isinstance(data.get('value'),list) or not 0<=data['totalItems']<=1000000:raise BillCollectionError('邀请记录分页结构变化')
            return data
        first=_validate_page(self.client.request_json('GET',INVITE_QUERY,params={**params,'pageNum':1}))
        total=first['totalItems'];total_pages=max(1,(total+19)//20)
        page_datas=[first]
        if total_pages>1:
            rest_params=[{**params,'pageNum':n} for n in range(2,total_pages+1)]
            rest_resps=_parallel_invite_get_json(self.client,INVITE_QUERY,rest_params,max_workers=10)
            for resp in rest_resps:
                page_datas.append(_validate_page(resp))
        count=0;pages=set();explicit=set();raw_records=[]
        for n,data in enumerate(page_datas,start=1):
            self.client.checkpoint();rows=data['value']
            if data['totalItems']!=total or len(rows)!=min(20,max(0,total-count)):raise BillCollectionError('邀请记录数量或分页发生变化，请重新读取')
            signature=canonical(rows)
            if rows and signature in pages:raise BillCollectionError('邀请接口重复返回同一页，未丢弃或重复统计')
            pages.add(signature)
            for record in rows:
                if not isinstance(record,dict):raise BillCollectionError('邀请记录结构变化')
                key=record.get('id',record.get('instanceId'))
                if key is not None:
                    key=str(key)
                    if key in explicit:raise BillCollectionError('邀请记录跨页编号重复，未静默去重')
                    explicit.add(key)
                raw_records.append(record);count+=1
        self.log(f'[下载] 邀请记录：共读取 {total_pages} 页，{count}/{total} 条')
        tids={number(rec['templateId']) for rec in raw_records}
        fetch_templates_concurrent(self.client,tids,shared_cache=self.shared_templates,max_workers=10)
        missing_templates={tid for tid in tids if self.shared_templates.get(tid) is None}
        city=scope.get('city',MERCHANT)
        all_months=scope.get('all_months',True)
        target_months=None if all_months else set(scope.get('months') or [scope['start'][:7]])
        if canonical(_validate_page(self.client.request_json('GET',INVITE_QUERY,params={**params,'pageNum':1})))!=canonical(first):raise BillCollectionError('采集期间邀请记录已变化，请重试全量读取')
        self._check(scope)
        if sorted(number(v['id']) for v in self.client.request_json('GET',INVITE_TEAMS)['data'])!=sorted(visible_ids) or merchant_teams(self.client.request_json('POST',TEAMS_URL,body={}),scope['agency_id'])!=current:raise BillCollectionError('采集期间站点权限或商家归属已变化')
        collected_rows=[]
        online_push_rows=[]
        inc_sep=scope.get('include_separation',False)
        from fengshen_activity_trace import reconcile_all_months_invites_with_ub, reconcile_month_invites_with_ub

        if target_months is not None:
            for ym in sorted(target_months):
                m_inv, m_push, _ = reconcile_month_invites_with_ub(
                    city=city,
                    agency_id=scope['agency_id'],
                    month=ym,
                    client=self.client,
                    live_recs=raw_records,
                    tpl_map=self.shared_templates,
                    include_separation=inc_sep,
                    cache=self.activity_cache,
                    log=self.log,
                )
                collected_rows.extend(m_inv)
                online_push_rows.extend(m_push)
        else:
            collected_rows, online_push_rows = reconcile_all_months_invites_with_ub(
                city=city,
                agency_id=scope['agency_id'],
                client=self.client,
                live_recs=raw_records,
                tpl_map=self.shared_templates,
                include_separation=inc_sep,
                cache=self.activity_cache,
                log=self.log,
            )
        if self.enrichment_ctx is not None and collected_rows:
            collected_rows=self.enrichment_ctx.enrich_rows(collected_rows,city=city,agency_id=scope['agency_id'])
        from fengshen_invite_progress import evaluate_invitation_progress

        progress_rows, rider_detail_rows = evaluate_invitation_progress(
            city=city,
            agency_id=scope['agency_id'],
            invite_rows=collected_rows,
            live_recs=raw_records,
            tpl_map=self.shared_templates,
            client=self.client,
            cache=self.activity_cache,
            log=self.log,
        )
        output=raw/'result.xlsx'
        write_invitation_workbook(
            output,
            collected_rows,
            sheet_title='邀请记录',
            progress_rows=(progress_rows or None),
            online_push_rows=(online_push_rows or None),
            rider_detail_rows=(rider_detail_rows or None),
        )
        atomic_json(raw/'result.json',{'rows':len(collected_rows),'progress_rows':len(progress_rows),'online_push_rows':len(online_push_rows),'rider_detail_rows':len(rider_detail_rows),'source_records':count,'bytes':output.stat().st_size,'sha256':checksum(output),'scope':scope,'pages':total_pages,'missing_templates':sorted(missing_templates)})
        return output
    def attendance(self,raw,scope):
        teams=merchant_teams(self.client.request_json('POST',TEAMS_URL,body={}),scope['agency_id']);ids=sorted(teams,key=int)
        today=dt.datetime.now(SHANGHAI).date();gray=self.client.request_json('POST',GRAY_URL,body={'params':{'request':{'teamIds':[int(v) for v in ids],'startDate':today.isoformat()}}}).get('result',{}).get('data')
        if not isinstance(gray,list) or any(not isinstance(r,dict) or number(r.get('teamId')) not in teams for r in gray):raise BillCollectionError('时段切换日期信息未完整返回，未猜测分段')
        breaks=sorted({date_value(r['grayDate']).isoformat() for r in gray if r.get('grayDate') and scope['start']<date_value(r['grayDate']).isoformat()<=scope['end']})
        plan={'scope':scope,'teams':teams,'segments':segments(scope['start'],scope['end'],breaks),'gray_dates':breaks}
        if (raw/'plan.json').exists() and load(raw/'plan.json')!=json.loads(json.dumps(plan)):raise BillCollectionError('原始团队或时段规则变化，保留旧分段，请重新核对范围')
        atomic_json(raw/'plan.json',plan);sources=[];receipts=[]
        seg_list=list(enumerate(plan['segments'],1))

        def _fetch_segment(item):
            index,(first,last)=item
            self._check(scope);folder=raw/(first+'_'+last);folder.mkdir(exist_ok=True);path=folder/'source.bin';proof=folder/'download.json';sent=folder/'submission.json';url_path=folder/'file-url.dpapi'
            request={'teamIds':[int(v) for v in ids],'startDate':first,'endDate':last};part_scope={**scope,'start':first,'end':last,'teams':ids}
            if proof.exists():
                if not checked_file(path,load(proof)):raise HttpTransportError(f'{first}至{last}原分段文件校验失败，未重新导出','validating','submitted')
                self.log(f'[恢复] 出勤明细第{index}/{len(plan["segments"])}段复用已下载文件')
            else:
                if sent.exists():
                    old=load(sent)
                    if old.get('scope')!=part_scope or old.get('submission_state')!='submitted' or not url_path.exists():raise HttpTransportError(f'{first}至{last}分段提交结果未知，禁止重复提交','submitting','unknown')
                    url=self.crypt(url_path.read_bytes(),decrypt=True).decode('utf8')
                else:
                    self.log(f'[导出] 出勤明细第{index}/{len(plan["segments"])}段：{first}至{last}')
                    payload,_=self.client.submit_once(ATTENDANCE_EXPORT,{'params':{'request':request}},sent,part_scope)
                    data=payload.get('result',{}).get('data');url=secure_file_url(data.get('url') if isinstance(data,dict) else None)
                    encrypted=self.crypt(url.encode('utf8'));temporary=url_path.with_suffix('.part');temporary.write_bytes(encrypted);os.replace(temporary,url_path)
                if path.exists():raise HttpTransportError('原分段文件存在但无完整校验凭据，请核对缓存','validating','submitted')
                self.log(f'[下载] 领取出勤明细第{index}/{len(plan["segments"])}段')
                self.client.download(url,path)
                atomic_json(proof,{'bytes':path.stat().st_size,'sha256':checksum(path),'scope':part_scope})
            self._check(scope)
            return (index,(path,first,last))

        if len(seg_list)>1:
            from concurrent.futures import ThreadPoolExecutor
            import contextvars
            max_w=min(4,len(seg_list))
            results_map={}
            with ThreadPoolExecutor(max_workers=max_w,thread_name_prefix='fs-att') as pool:
                futs=[pool.submit(contextvars.copy_context().run,_fetch_segment,item) for item in seg_list]
                for fut in futs:
                    idx,res_tuple=fut.result()
                    results_map[idx]=res_tuple
            sources=[results_map[idx] for idx,_ in seg_list]
        else:
            for item in seg_list:
                _,res_tuple=_fetch_segment(item)
                sources.append(res_tuple)
        headers=None;book=None;temporary=raw/'result.xlsx.part';total=0
        try:
            for path,first,last in sources:
                folder=path.parent/'tables';folder.mkdir(exist_ok=True);part_count=0
                for rows in _source_tables(path,folder):
                    current=None
                    for _ in range(20):
                        row=next(rows,None)
                        if row is None:break
                        titles=[str(v or '').strip() for v in row]
                        date_index=next((i for i,h in enumerate(titles) if h.replace(' ','') in ('日期','出勤日期','考勤日期','统计日期','统计时间','排班日期','考核日期')),None)
                        if date_index is not None and len(titles)>2:current=titles;break
                    if current is None:raise BillCollectionError(f'{first}至{last}明细缺少可核实的日期表头，原文件已保留')
                    if headers is None:
                        hours_index=next((i for i,h in enumerate(current) if h=='有效在线时长'),None)
                        if hours_index is None:raise BillCollectionError('出勤明细缺少有效在线时长列，未添加小时值列，原文件已保留')
                        headers=current;book=TabularWorkbook(temporary,[*current,'有效在线时长'],'出勤明细',json.dumps(scope,ensure_ascii=False),ATTENDANCE_WIDTHS,numeric_columns=(len(current),),header_fill='FCE4D3',header_q_fill='FFFF00',row_height=None,default_row_height=16.5,show_gridlines=True,auto_filter=False,source_url='https://r.ele.me/pikipek/schedule.html?platform=fs&subtype=ub#/group/schedule/attendance-statistic');book.__enter__()
                    if current!=headers:raise BillCollectionError('分段表头不一致，未丢弃字段或强行合并')
                    _date_iso_cache={};_hours_cache={};expected_cols=len(headers)
                    for row in rows:
                        if total&255==0:self.client.checkpoint()
                        row=list(row)
                        if not any(v not in (None,'') for v in row):continue
                        if len(row)!=expected_cols:raise BillCollectionError('出勤明细列数变化')
                        raw_day=row[date_index]
                        if type(raw_day) is str:
                            day=_date_iso_cache.get(raw_day)
                            if day is None:
                                day=date_value(raw_day).isoformat()
                                _date_iso_cache[raw_day]=day
                        else:
                            day=date_value(raw_day).isoformat()
                        if not first<=day<=last:raise BillCollectionError(f'{first}至{last}分段返回范围外日期，未合并')
                        raw_h=row[hours_index]
                        if type(raw_h) is str:
                            h_val=_hours_cache.get(raw_h)
                            if h_val is None:
                                h_val=hours_value(raw_h)
                                _hours_cache[raw_h]=h_val
                        else:
                            h_val=hours_value(raw_h)
                        book.append([*row,h_val]);part_count+=1;total+=1
                    self.client.checkpoint()
                receipts.append({**receipt_line({**scope,'start':first,'end':last},part_count),'version':f'{len(receipts)+1}/{len(sources)}','status':'骑手出勤明细'});self.log(f'[完成] 已合并{first}至{last}，{part_count}行')
            if book is None:raise BillCollectionError('出勤导出没有可读取的明细表头')
            self._check(scope);book.finish(receipts)
        finally:
            if book is not None:book.__exit__(None,None,None)
        output=raw/'result.xlsx';os.replace(temporary,output);atomic_json(raw/'result.json',{'rows':total,'segments':len(sources),'scope':scope,'bytes':output.stat().st_size,'sha256':checksum(output)})
        return output
