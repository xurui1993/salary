import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertCircle,
  CalendarRange,
  Check,
  Clock3,
  Copy,
  Download,
  FileSpreadsheet,
  FileWarning,
  FolderKanban,
  KeyRound,
  ListFilter,
  Loader2,
  RefreshCw,
  RotateCcw,
  Search,
  SlidersHorizontal,
  Users,
  WalletCards,
  X,
} from 'lucide-react';
import { WorkbenchDatePicker } from './WorkbenchDatePicker';
import { SkeletonRows } from './SkeletonRows';
import { saveDownloadBlob } from '../lib/outputDownload';

export type FengshenQueryModuleKey =
  | 'fengshen_waybill'
  | 'fengshen_detail'
  | 'fengshen_violations'
  | 'fengshen_salary_config'
  | 'fengshen_rider_bill'
  | 'fengshen_invitation';

type QueryMode = 'filter' | 'batch';

interface ModuleSpec {
  key: FengshenQueryModuleKey;
  backendKey: string;
  endpoint: string;
  category: string;
  title: string;
  description: string;
  filterMode: 'date_range' | 'month' | 'none' | 'pending';
  hasTeams: boolean;
  teamFilterKind: 'id' | 'name';
  hasTimeBasis?: boolean;
  hasWaybillState?: boolean;
  hasAppealStatus?: boolean;
  hasSettleStatus?: boolean;
  hasInviteStatus?: boolean;
  keywordPlaceholder: string;
  batchHint: string;
  batchPlaceholder: string;
}

const MODULE_SPECS: Record<FengshenQueryModuleKey, ModuleSpec> = {
  fengshen_waybill: {
    key: 'fengshen_waybill',
    backendKey: 'waybill',
    endpoint: '/api/query/fengshen/waybill',
    category: '数据分析',
    title: '运单数据（新）',
    description: '直连风神运单接口，支持按城市、日期、站点、运单状态精准检索与批量核查并全量导出 Excel',
    filterMode: 'date_range',
    hasTeams: true,
    teamFilterKind: 'name',
    hasTimeBasis: true,
    hasWaybillState: true,
    keywordPlaceholder: '搜索运单号 / 骑手姓名 / 骑手ID…',
    batchHint: '支持粘贴运单号、骑手姓名或骑手ID（换行 / 逗号 / 分号分隔，单次最多 200 条）',
    batchPlaceholder: '每行粘贴一个运单号或骑手姓名，例如：\n100028341298\n张三',
  },
  fengshen_detail: {
    key: 'fengshen_detail',
    backendKey: 'detail',
    endpoint: '/api/query/fengshen/detail',
    category: '数据分析',
    title: '数据详情',
    description: '直连风神骑手数据明细接口，支持按城市、站点与日期范围精准筛选、批量核查并导出 Excel',
    filterMode: 'date_range',
    hasTeams: true,
    teamFilterKind: 'id',
    keywordPlaceholder: '搜索骑手姓名 / 骑手ID / 站点…',
    batchHint: '支持粘贴骑手姓名或骑手ID（换行 / 逗号 / 分号分隔，单次最多 200 条）',
    batchPlaceholder: '每行粘贴一个骑手姓名或骑手ID，例如：\n张三\n100028341',
  },
  fengshen_violations: {
    key: 'fengshen_violations',
    backendKey: 'violations',
    endpoint: '/api/query/fengshen/violations',
    category: '申述管理',
    title: '服务奖惩',
    description: '拉取风神服务奖惩明细（后端缓存 5 分钟），支持按城市、站点、申诉状态筛选、批量核查与金额统计导出',
    filterMode: 'date_range',
    hasTeams: true,
    teamFilterKind: 'name',
    hasAppealStatus: true,
    keywordPlaceholder: '搜索运单号 / 违规编号 / 骑手姓名 / 原因…',
    batchHint: '支持粘贴运单号、违规编号、骑手姓名或骑手ID（换行 / 逗号 / 分号分隔，单次最多 200 条）',
    batchPlaceholder: '每行粘贴一个运单号、违规编号或骑手姓名，例如：\n100028341298\n张三',
  },
  fengshen_salary_config: {
    key: 'fengshen_salary_config',
    backendKey: 'salary_config',
    endpoint: '/api/query/fengshen/salary-config',
    category: '财务管理',
    title: '薪资配置台',
    description: '预留风神财务管理薪资配置台查询入口，待补充真实抓包协议后无缝接入',
    filterMode: 'pending',
    hasTeams: false,
    teamFilterKind: 'name',
    keywordPlaceholder: '关键词',
    batchHint: '',
    batchPlaceholder: '',
  },
  fengshen_rider_bill: {
    key: 'fengshen_rider_bill',
    backendKey: 'rider_bill',
    endpoint: '/api/query/fengshen/rider-bill',
    category: '财务管理',
    title: '骑手账单管家',
    description: '直连风神月度 UB 账单接口，按月份与城市检索骑手账单、统计应发金额并全量导出 Excel',
    filterMode: 'month',
    hasTeams: true,
    teamFilterKind: 'name',
    hasSettleStatus: true,
    keywordPlaceholder: '搜索骑手姓名 / 骑手ID / 站点…',
    batchHint: '支持粘贴骑手姓名或骑手ID（换行 / 逗号 / 分号分隔，单次最多 200 条）',
    batchPlaceholder: '每行粘贴一个骑手姓名或骑手ID，例如：\n张三\n100028341',
  },
  fengshen_invitation: {
    key: 'fengshen_invitation',
    backendKey: 'invitation',
    endpoint: '/api/query/fengshen/invitation',
    category: '骑手管理 · 招募工具',
    title: '邀请活动（新）',
    description: '直连风神邀请活动实例接口，按城市、站点、邀请与入职状态精准核查新人礼达成记录并导出 Excel',
    filterMode: 'none',
    hasTeams: true,
    teamFilterKind: 'id',
    hasInviteStatus: true,
    keywordPlaceholder: '搜索邀请人 / 新人姓名 / 手机号 / 站点…',
    batchHint: '支持粘贴邀请人姓名、新人姓名、手机号或骑手ID（换行 / 逗号 / 分号分隔，单次最多 200 条）',
    batchPlaceholder: '每行粘贴一个姓名、手机号或骑手ID，例如：\n张三\n13800138000',
  },
};

interface AgencyOption {
  id: string;
  name: string;
  cityName?: string;
}

interface TeamOption {
  id: string;
  name: string;
}

interface QueryColumn {
  key: string;
  label: string;
  width?: number;
  copyable?: boolean;
  badge?: boolean;
  amount?: boolean;
}

interface QueryResponse {
  agencyId?: string;
  agencyName?: string;
  page: number;
  pageSize: number;
  total: number;
  rows: Record<string, string>[];
  columns: QueryColumn[];
  cached?: boolean;
  truncated?: boolean;
  query_count?: number;
  matched_queries?: string[];
  unmatched_queries?: string[];
  summary?: {
    totalRows?: number;
    rawRows?: number;
    pageRows?: number;
    amountLabel?: string;
    amountValue?: string;
  };
}

interface FengshenQueryPanelProps {
  moduleKey: FengshenQueryModuleKey;
  apiFetch: (url: string, init?: RequestInit) => Promise<Response>;
  active?: boolean;
  onRequestFengshenLogin?: () => void;
}

const TOKEN_SPLIT_RE = /[\r\n,，;；\t]+/;

function parseBatchTokens(raw: string): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const piece of raw.split(TOKEN_SPLIT_RE)) {
    const t = piece.trim();
    if (!t || seen.has(t)) continue;
    seen.add(t);
    out.push(t);
    if (out.length >= 200) break;
  }
  return out;
}

function isoDateDaysAgo(daysAgo: number): string {
  const now = new Date();
  now.setDate(now.getDate() - daysAgo);
  const y = now.getFullYear();
  const m = String(now.getMonth() + 1).padStart(2, '0');
  const d = String(now.getDate()).padStart(2, '0');
  return `${y}-${m}-${d}`;
}

function currentMonthStr(): string {
  const now = new Date();
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}`;
}

function renderModuleIcon(key: FengshenQueryModuleKey) {
  switch (key) {
    case 'fengshen_waybill':
      return <FileSpreadsheet size={17} />;
    case 'fengshen_detail':
      return <FolderKanban size={17} />;
    case 'fengshen_violations':
      return <FileWarning size={17} />;
    case 'fengshen_salary_config':
      return <SlidersHorizontal size={17} />;
    case 'fengshen_rider_bill':
      return <WalletCards size={17} />;
    case 'fengshen_invitation':
      return <Users size={17} />;
  }
}

export function FengshenQueryPanel({
  moduleKey,
  apiFetch,
  active = true,
  onRequestFengshenLogin,
}: FengshenQueryPanelProps) {
  const spec = MODULE_SPECS[moduleKey];

  const [queryMode, setQueryMode] = useState<QueryMode>('filter');
  const [agencies, setAgencies] = useState<AgencyOption[]>([]);
  const [agencyId, setAgencyId] = useState('');
  const [accountLabel, setAccountLabel] = useState('');
  const [teams, setTeams] = useState<TeamOption[]>([]);
  const [teamValue, setTeamValue] = useState('');

  const [startDate, setStartDate] = useState(() => isoDateDaysAgo(6));
  const [endDate, setEndDate] = useState(() => isoDateDaysAgo(0));
  const [month, setMonth] = useState(() => currentMonthStr());
  const [timeBasis, setTimeBasis] = useState<'finish' | 'created'>('finish');
  const [waybillState, setWaybillState] = useState('');
  const [appealStatus, setAppealStatus] = useState('');
  const [settleStatus, setSettleStatus] = useState('');
  const [inviteStatus, setInviteStatus] = useState('');
  const [entryStatus, setEntryStatus] = useState('');
  const [keyword, setKeyword] = useState('');

  const [batchText, setBatchText] = useState('');
  const [batchStats, setBatchStats] = useState<{
    queryCount: number;
    matchedQueries: string[];
    unmatchedQueries: string[];
  } | null>(null);

  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);
  const [loadingAgencies, setLoadingAgencies] = useState(false);
  const [loading, setLoading] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [authRequired, setAuthRequired] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [copiedKey, setCopiedKey] = useState('');
  const [result, setResult] = useState<QueryResponse | null>(null);

  const initializedRef = useRef(false);
  const batchTokens = useMemo(() => parseBatchTokens(batchText), [batchText]);

  const parseErrorResponse = async (res: Response): Promise<{ auth: boolean; message: string }> => {
    try {
      const data = await res.json();
      const detail = data?.detail;
      if (res.status === 401 || detail?.code === 'FENGSHEN_AUTH_REQUIRED') {
        return {
          auth: true,
          message:
            (typeof detail === 'object' ? detail?.message : detail) ||
            '风神未登录或会话已失效，请先完成风神认证',
        };
      }
      return {
        auth: false,
        message:
          (typeof detail === 'string' ? detail : detail?.message) ||
          data?.message ||
          `请求失败（HTTP ${res.status}）`,
      };
    } catch {
      return {
        auth: res.status === 401,
        message: res.status === 401 ? '风神未登录或会话已失效，请先完成风神认证' : `请求失败（HTTP ${res.status}）`,
      };
    }
  };

  interface FilterOverrides {
    agencyId?: string;
    teamValue?: string;
    startDate?: string;
    endDate?: string;
    month?: string;
    timeBasis?: 'finish' | 'created';
    waybillState?: string;
    appealStatus?: string;
    settleStatus?: string;
    inviteStatus?: string;
    entryStatus?: string;
    keyword?: string;
    refresh?: boolean;
  }

  const resolveFilters = useCallback(
    (ov?: FilterOverrides) => ({
      agencyId: ov?.agencyId !== undefined ? ov.agencyId : agencyId,
      teamValue: ov?.teamValue !== undefined ? ov.teamValue : teamValue,
      startDate: ov?.startDate !== undefined ? ov.startDate : startDate,
      endDate: ov?.endDate !== undefined ? ov.endDate : endDate,
      month: ov?.month !== undefined ? ov.month : month,
      timeBasis: ov?.timeBasis !== undefined ? ov.timeBasis : timeBasis,
      waybillState: ov?.waybillState !== undefined ? ov.waybillState : waybillState,
      appealStatus: ov?.appealStatus !== undefined ? ov.appealStatus : appealStatus,
      settleStatus: ov?.settleStatus !== undefined ? ov.settleStatus : settleStatus,
      inviteStatus: ov?.inviteStatus !== undefined ? ov.inviteStatus : inviteStatus,
      entryStatus: ov?.entryStatus !== undefined ? ov.entryStatus : entryStatus,
      keyword: ov?.keyword !== undefined ? ov.keyword : keyword,
      refresh: Boolean(ov?.refresh),
    }),
    [
      agencyId,
      teamValue,
      startDate,
      endDate,
      month,
      timeBasis,
      waybillState,
      appealStatus,
      settleStatus,
      inviteStatus,
      entryStatus,
      keyword,
    ],
  );

  const loadTeams = useCallback(
    async (targetAgencyId: string) => {
      if (!spec.hasTeams || !targetAgencyId) {
        setTeams([]);
        return;
      }
      try {
        const res = await apiFetch(
          `/api/query/fengshen/teams?agency_id=${encodeURIComponent(targetAgencyId)}`,
        );
        if (!res.ok) return;
        const data = await res.json();
        setTeams(Array.isArray(data?.teams) ? data.teams : []);
      } catch {
        setTeams([]);
      }
    },
    [apiFetch, spec.hasTeams],
  );

  const loadList = useCallback(
    async (targetPage = page, targetPageSize = pageSize, ov?: FilterOverrides) => {
      if (spec.filterMode === 'pending') return;
      const f = resolveFilters(ov);
      setLoading(true);
      setError('');
      try {
        const params = new URLSearchParams();
        if (f.agencyId) params.set('agency_id', f.agencyId);
        if (spec.hasTeams && f.teamValue) {
          if (spec.teamFilterKind === 'id') {
            params.set('team_id', f.teamValue);
          } else {
            params.set('team_name', f.teamValue);
          }
        }
        if (spec.filterMode === 'date_range') {
          if (f.startDate) params.set('start_date', f.startDate);
          if (f.endDate) params.set('end_date', f.endDate);
        } else if (spec.filterMode === 'month') {
          if (f.month) params.set('month', f.month);
        }
        if (spec.hasTimeBasis) params.set('time_basis', f.timeBasis);
        if (spec.hasWaybillState && f.waybillState) params.set('state', f.waybillState);
        if (spec.hasAppealStatus && f.appealStatus) params.set('appeal_status', f.appealStatus);
        if (spec.hasSettleStatus && f.settleStatus) params.set('settle_status', f.settleStatus);
        if (spec.hasInviteStatus) {
          if (f.inviteStatus) params.set('invite_status', f.inviteStatus);
          if (f.entryStatus) params.set('entry_status', f.entryStatus);
        }
        if (f.keyword.trim()) params.set('keyword', f.keyword.trim());
        if (f.refresh) params.set('refresh', 'true');
        params.set('page', String(targetPage));
        params.set('page_size', String(targetPageSize));

        const res = await apiFetch(`${spec.endpoint}?${params.toString()}`);
        if (!res.ok) {
          const parsed = await parseErrorResponse(res);
          setAuthRequired(parsed.auth);
          setError(parsed.message);
          return;
        }
        const data: QueryResponse = await res.json();
        setAuthRequired(false);
        setResult(data);
        setPage(targetPage);
        if (!f.agencyId && data.agencyId) {
          setAgencyId(data.agencyId);
        }
      } catch (err) {
        setError(err instanceof Error ? err.message : '查询失败，请稍后重试');
      } finally {
        setLoading(false);
      }
    },
    [apiFetch, page, pageSize, resolveFilters, spec],
  );

  const runBatchQuery = useCallback(
    async (ov?: FilterOverrides) => {
      if (spec.filterMode === 'pending') return;
      if (batchTokens.length === 0) {
        setError('请先粘贴需要核查的名单后再查询。');
        return;
      }
      const f = resolveFilters(ov);
      setLoading(true);
      setError('');
      try {
        const res = await apiFetch(`/api/query/fengshen/${spec.backendKey}/batch`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            mode: 'batch',
            agency_id: f.agencyId || null,
            team_id: spec.hasTeams && spec.teamFilterKind === 'id' ? f.teamValue || null : null,
            team_name: spec.hasTeams && spec.teamFilterKind === 'name' ? f.teamValue || null : null,
            start_date: spec.filterMode === 'date_range' ? f.startDate : null,
            end_date: spec.filterMode === 'date_range' ? f.endDate : null,
            month: spec.filterMode === 'month' ? f.month : null,
            time_basis: f.timeBasis,
            state: f.waybillState || null,
            appeal_status: f.appealStatus || null,
            settle_status: f.settleStatus || null,
            invite_status: f.inviteStatus || null,
            entry_status: f.entryStatus || null,
            queries: batchTokens,
            refresh: f.refresh,
          }),
        });
        if (!res.ok) {
          const parsed = await parseErrorResponse(res);
          setAuthRequired(parsed.auth);
          setError(parsed.message);
          return;
        }
        const data: QueryResponse = await res.json();
        setAuthRequired(false);
        setResult(data);
        setPage(1);
        setBatchStats({
          queryCount: Number(data.query_count || batchTokens.length),
          matchedQueries: Array.isArray(data.matched_queries) ? data.matched_queries : [],
          unmatchedQueries: Array.isArray(data.unmatched_queries) ? data.unmatched_queries : [],
        });
      } catch (err) {
        setError(err instanceof Error ? err.message : '批量核查失败，请稍后重试');
      } finally {
        setLoading(false);
      }
    },
    [apiFetch, batchTokens, resolveFilters, spec],
  );

  const loadAgenciesAndInit = useCallback(async () => {
    if (spec.filterMode === 'pending') return;
    setLoadingAgencies(true);
    try {
      const res = await apiFetch('/api/query/fengshen/agencies');
      if (!res.ok) {
        const parsed = await parseErrorResponse(res);
        setAuthRequired(parsed.auth);
        setError(parsed.message);
        return;
      }
      const data = await res.json();
      const list: AgencyOption[] = Array.isArray(data?.agencies) ? data.agencies : [];
      const initialId = String(data?.currentAgencyId || list[0]?.id || '');
      setAgencies(list);
      setAccountLabel(String(data?.accountLabel || ''));
      setAuthRequired(false);
      setError('');
      setAgencyId(initialId);
      if (initialId) {
        void loadTeams(initialId);
      }
      void loadList(1, pageSize, { agencyId: initialId });
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载风神城市列表失败');
    } finally {
      setLoadingAgencies(false);
    }
  }, [apiFetch, loadList, loadTeams, pageSize, spec.filterMode]);

  useEffect(() => {
    if (!active || spec.filterMode === 'pending') return;
    if (!initializedRef.current) {
      initializedRef.current = true;
      void loadAgenciesAndInit();
    }
  }, [active, spec.filterMode, loadAgenciesAndInit]);

  useEffect(() => {
    if (!notice) return;
    const t = window.setTimeout(() => setNotice(''), 3600);
    return () => window.clearTimeout(t);
  }, [notice]);

  const handleCopy = (val: string, key: string) => {
    if (!val) return;
    navigator.clipboard
      ?.writeText(val)
      .then(() => {
        setCopiedKey(key);
        window.setTimeout(() => setCopiedKey(prev => (prev === key ? '' : prev)), 1500);
      })
      .catch(() => {});
  };

  const handleExport = async () => {
    if (spec.filterMode === 'pending' || exporting) return;
    if (queryMode === 'batch' && batchTokens.length === 0) {
      setError('请先输入批量查询名单后再导出。');
      return;
    }
    const f = resolveFilters();
    setExporting(true);
    setError('');
    try {
      const res = await apiFetch(`/api/query/fengshen/export/${spec.backendKey}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          mode: queryMode,
          agency_id: f.agencyId || null,
          team_id: spec.hasTeams && spec.teamFilterKind === 'id' ? f.teamValue || null : null,
          team_name: spec.hasTeams && spec.teamFilterKind === 'name' ? f.teamValue || null : null,
          start_date: spec.filterMode === 'date_range' ? f.startDate : null,
          end_date: spec.filterMode === 'date_range' ? f.endDate : null,
          month: spec.filterMode === 'month' ? f.month : null,
          time_basis: f.timeBasis,
          state: f.waybillState || null,
          appeal_status: f.appealStatus || null,
          settle_status: f.settleStatus || null,
          invite_status: f.inviteStatus || null,
          entry_status: f.entryStatus || null,
          keyword: queryMode === 'filter' ? f.keyword.trim() : '',
          queries: queryMode === 'batch' ? batchTokens : [],
        }),
      });
      if (!res.ok) {
        const parsed = await parseErrorResponse(res);
        setAuthRequired(parsed.auth);
        setError(parsed.message);
        return;
      }
      const blob = await res.blob();
      const disposition = res.headers.get('content-disposition') || '';
      const match = /filename\*=UTF-8''([^;]+)/i.exec(disposition);
      const filename = match ? decodeURIComponent(match[1]) : `${spec.title}.xlsx`;
      saveDownloadBlob(blob, filename);
      setNotice(`已导出：${filename}`);
    } catch (err) {
      setError(err instanceof Error ? err.message : '导出失败，请稍后重试');
    } finally {
      setExporting(false);
    }
  };

  const handleReset = () => {
    const defStart = isoDateDaysAgo(6);
    const defEnd = isoDateDaysAgo(0);
    const defMonth = currentMonthStr();
    setTeamValue('');
    setStartDate(defStart);
    setEndDate(defEnd);
    setMonth(defMonth);
    setTimeBasis('finish');
    setWaybillState('');
    setAppealStatus('');
    setSettleStatus('');
    setInviteStatus('');
    setEntryStatus('');
    setKeyword('');
    setBatchText('');
    setBatchStats(null);
    setPage(1);
    if (queryMode === 'filter') {
      void loadList(1, pageSize, {
        teamValue: '',
        startDate: defStart,
        endDate: defEnd,
        month: defMonth,
        timeBasis: 'finish',
        waybillState: '',
        appealStatus: '',
        settleStatus: '',
        inviteStatus: '',
        entryStatus: '',
        keyword: '',
      });
    } else {
      setResult(null);
    }
  };

  const hasFilters = Boolean(
    teamValue ||
      waybillState ||
      appealStatus ||
      settleStatus ||
      inviteStatus ||
      entryStatus ||
      keyword.trim() ||
      (queryMode === 'batch' && batchTokens.length > 0),
  );

  const total = result?.total ?? 0;
  const totalPages = Math.max(1, Math.ceil(total / pageSize));

  if (spec.filterMode === 'pending') {
    return (
      <section className="pa-page" aria-label={spec.title}>
        <div className="wbx-card pa-shell">
          <header className="pa-header">
            <div className="pa-header__lead">
              <span className="pa-header__icon" aria-hidden="true">
                {renderModuleIcon(spec.key)}
              </span>
              <div className="pa-header__titles">
                <div className="pa-header__title-row">
                  <h2>{spec.title}</h2>
                  <span className="pa-badge pa-badge--source">风神 · {spec.category}</span>
                  <span className="pa-badge pa-badge--range">待接入协议</span>
                </div>
                <p>{spec.description}</p>
              </div>
            </div>
          </header>
          <div className="p-5">
            <div className="rounded-xl border border-[var(--wbx-border)] bg-[var(--wbx-surface-muted)] p-4 text-[13px] text-[var(--wbx-text-secondary)] space-y-2 leading-relaxed">
              <p className="font-semibold text-[var(--wbx-text)]">当前模块入口已就绪，等待补充风神真实接口协议</p>
              <p>
                代码库中尚未采集风神「财务管理 → 薪资配置台」的页面请求协议（接口 URL、查询参数与返回结构）。为保证数据准确，不编造接口参数。
              </p>
              <p>
                只需在浏览器中打开风神「薪资配置台」，导出一条列表查询请求的 HAR 或 cURL 提供后，即可直接接通在线筛选、批量核查与导出。
              </p>
            </div>
          </div>
        </div>
      </section>
    );
  }

  return (
    <section className="pa-page" aria-label={spec.title}>
      <div className="wbx-card pa-shell">
        {/* 顶栏（对齐蓝橙查询 pa-header） */}
        <header className="pa-header">
          <div className="pa-header__lead">
            <span className="pa-header__icon" aria-hidden="true">
              {renderModuleIcon(spec.key)}
            </span>
            <div className="pa-header__titles">
              <div className="pa-header__title-row">
                <h2>{spec.title}</h2>
                <span className="pa-badge pa-badge--source">风神 · {spec.category}</span>
                <span className="pa-meta-pill is-primary tabular-nums">
                  匹配 <strong>{total.toLocaleString()}</strong> 条
                </span>
                {result?.summary?.amountLabel && result?.summary?.amountValue && (
                  <span className="pa-meta-pill tabular-nums">
                    {result.summary.amountLabel.replace('（元）', '')}{' '}
                    <strong>{result.summary.amountValue}</strong>
                  </span>
                )}
                {spec.filterMode === 'date_range' && (
                  <span className="pa-badge pa-badge--range tabular-nums">
                    <CalendarRange size={11.5} aria-hidden="true" />
                    <span>
                      {startDate} ~ {endDate}
                    </span>
                  </span>
                )}
                {result?.cached && (
                  <span className="pa-badge pa-badge--range" title="命中后端 5 分钟短时缓存，点击刷新可强制拉取最新数据">
                    <Clock3 size={11} aria-hidden="true" />
                    <span>5分钟缓存</span>
                  </span>
                )}
                {accountLabel && (
                  <span className="text-[11.5px] text-[var(--wbx-text-subtle)]">{accountLabel}</span>
                )}
              </div>
              <p>{spec.description}</p>
            </div>
          </div>

          <div className="pa-header__actions">
            <div className="pq-match-segment" role="group" aria-label="查询方式切换">
              <button
                type="button"
                className={`pq-match-segment__btn${queryMode === 'filter' ? ' is-active' : ''}`}
                aria-pressed={queryMode === 'filter'}
                onClick={() => {
                  if (queryMode === 'filter') return;
                  setQueryMode('filter');
                  setError('');
                  setBatchStats(null);
                  void loadList(1, pageSize);
                }}
              >
                条件检索
              </button>
              <button
                type="button"
                className={`pq-match-segment__btn${queryMode === 'batch' ? ' is-active' : ''}`}
                aria-pressed={queryMode === 'batch'}
                onClick={() => {
                  setQueryMode('batch');
                  setError('');
                }}
              >
                批量名单
              </button>
            </div>
            <button
              type="button"
              className="wbx-btn wbx-btn--sm"
              disabled={loading}
              onClick={() =>
                queryMode === 'batch'
                  ? void runBatchQuery({ refresh: true })
                  : void loadList(page, pageSize, { refresh: true })
              }
            >
              <RefreshCw size={13} className={loading ? 'animate-spin' : ''} />
              <span>刷新</span>
            </button>
            <button
              type="button"
              className="wbx-btn wbx-btn--sm wbx-btn--primary"
              disabled={exporting || loading || authRequired}
              onClick={() => void handleExport()}
            >
              {exporting ? <Loader2 size={13} className="animate-spin" /> : <Download size={13} />}
              <span>{exporting ? '正在导出…' : '导出 Excel'}</span>
            </button>
          </div>
        </header>

        {/* 精致筛选工具栏（对齐蓝橙 pa-toolbar） */}
        <form
          onSubmit={e => {
            e.preventDefault();
            if (queryMode === 'batch') {
              void runBatchQuery();
            } else {
              setPage(1);
              void loadList(1, pageSize);
            }
          }}
          className="pa-toolbar"
        >
          <div className="pa-toolbar__group">
            <select
              aria-label="选择城市"
              value={agencyId}
              disabled={loadingAgencies || authRequired}
              onChange={e => {
                const next = e.target.value;
                setAgencyId(next);
                setTeamValue('');
                void loadTeams(next);
                if (queryMode === 'filter') {
                  setPage(1);
                  void loadList(1, pageSize, { agencyId: next, teamValue: '' });
                }
              }}
              className="pa-select pa-select--sm"
            >
              {agencies.length === 0 ? (
                <option value="">{loadingAgencies ? '加载城市…' : '当前城市'}</option>
              ) : (
                agencies.map(ag => (
                  <option key={ag.id} value={ag.id}>
                    {ag.cityName || ag.name}
                  </option>
                ))
              )}
            </select>

            {spec.filterMode === 'month' && (
              <WorkbenchDatePicker
                mode="month"
                compact
                prefixLabel="账期"
                placeholder="选择月份"
                ariaLabel="按月份筛选"
                value={month}
                onChange={next => {
                  if (!next) return;
                  setMonth(next);
                  if (queryMode === 'filter') {
                    setPage(1);
                    void loadList(1, pageSize, { month: next });
                  }
                }}
              />
            )}

            {spec.filterMode === 'date_range' && (
              <>
                <WorkbenchDatePicker
                  mode="date"
                  compact
                  prefixLabel="开始"
                  placeholder="开始日期"
                  ariaLabel="开始日期"
                  value={startDate}
                  onChange={next => {
                    if (!next) return;
                    setStartDate(next);
                    if (queryMode === 'filter') {
                      setPage(1);
                      void loadList(1, pageSize, { startDate: next });
                    }
                  }}
                />
                <WorkbenchDatePicker
                  mode="date"
                  compact
                  prefixLabel="结束"
                  placeholder="结束日期"
                  ariaLabel="结束日期"
                  value={endDate}
                  onChange={next => {
                    if (!next) return;
                    setEndDate(next);
                    if (queryMode === 'filter') {
                      setPage(1);
                      void loadList(1, pageSize, { endDate: next });
                    }
                  }}
                />
              </>
            )}

            {spec.hasTeams && (
              <select
                aria-label="按站点筛选"
                value={teamValue}
                disabled={authRequired}
                onChange={e => {
                  const next = e.target.value;
                  setTeamValue(next);
                  if (queryMode === 'filter') {
                    setPage(1);
                    void loadList(1, pageSize, { teamValue: next });
                  }
                }}
                className="pa-select"
              >
                <option value="">全部站点</option>
                {teams.map(t => (
                  <option key={t.id} value={spec.teamFilterKind === 'id' ? t.id : t.name}>
                    {t.name}
                  </option>
                ))}
              </select>
            )}

            {spec.hasTimeBasis && (
              <select
                aria-label="时间口径"
                value={timeBasis}
                onChange={e => {
                  const next = e.target.value as 'finish' | 'created';
                  setTimeBasis(next);
                  if (queryMode === 'filter') {
                    setPage(1);
                    void loadList(1, pageSize, { timeBasis: next });
                  }
                }}
                className="pa-select pa-select--sm"
              >
                <option value="finish">按完成时间</option>
                <option value="created">按创建时间</option>
              </select>
            )}

            {spec.hasWaybillState && (
              <select
                aria-label="按运单状态筛选"
                value={waybillState}
                onChange={e => {
                  const next = e.target.value;
                  setWaybillState(next);
                  if (queryMode === 'filter') {
                    setPage(1);
                    void loadList(1, pageSize, { waybillState: next });
                  }
                }}
                className="pa-select pa-select--sm"
              >
                <option value="">全部状态</option>
                <option value="已完成">已完成</option>
                <option value="已取消">已取消</option>
                <option value="配送中">配送中</option>
                <option value="异常">异常</option>
              </select>
            )}

            {spec.hasAppealStatus && (
              <select
                aria-label="按申诉状态筛选"
                value={appealStatus}
                onChange={e => {
                  const next = e.target.value;
                  setAppealStatus(next);
                  if (queryMode === 'filter') {
                    setPage(1);
                    void loadList(1, pageSize, { appealStatus: next });
                  }
                }}
                className="pa-select pa-select--sm"
              >
                <option value="">全部申诉状态</option>
                <option value="未申诉">未申诉</option>
                <option value="申诉中">申诉中</option>
                <option value="申诉成功">申诉成功</option>
                <option value="申诉失败">申诉失败</option>
              </select>
            )}

            {spec.hasSettleStatus && (
              <select
                aria-label="按结算状态筛选"
                value={settleStatus}
                onChange={e => {
                  const next = e.target.value;
                  setSettleStatus(next);
                  if (queryMode === 'filter') {
                    setPage(1);
                    void loadList(1, pageSize, { settleStatus: next });
                  }
                }}
                className="pa-select pa-select--sm"
              >
                <option value="">全部结算状态</option>
                <option value="已结算">已结算</option>
                <option value="待结算">待结算</option>
                <option value="结算中">结算中</option>
              </select>
            )}

            {spec.hasInviteStatus && (
              <>
                <select
                  aria-label="按邀请状态筛选"
                  value={inviteStatus}
                  onChange={e => {
                    const next = e.target.value;
                    setInviteStatus(next);
                    if (queryMode === 'filter') {
                      setPage(1);
                      void loadList(1, pageSize, { inviteStatus: next });
                    }
                  }}
                  className="pa-select pa-select--sm"
                >
                  <option value="">全部邀请状态</option>
                  <option value="进行中">进行中</option>
                  <option value="有效邀请">有效邀请</option>
                  <option value="无效邀请">无效邀请</option>
                </select>
                <select
                  aria-label="按入职状态筛选"
                  value={entryStatus}
                  onChange={e => {
                    const next = e.target.value;
                    setEntryStatus(next);
                    if (queryMode === 'filter') {
                      setPage(1);
                      void loadList(1, pageSize, { entryStatus: next });
                    }
                  }}
                  className="pa-select pa-select--sm"
                >
                  <option value="">全部入职状态</option>
                  <option value="已入职">已入职</option>
                  <option value="未入职">未入职</option>
                </select>
              </>
            )}
          </div>

          {queryMode === 'filter' ? (
            <div className="pa-toolbar__search">
              <div className="pa-search-box ra-search-box">
                <Search size={13.5} className="pa-search-box__icon" aria-hidden="true" />
                <input
                  type="text"
                  value={keyword}
                  onChange={e => setKeyword(e.target.value)}
                  placeholder={spec.keywordPlaceholder}
                  aria-label={spec.keywordPlaceholder}
                  className="pa-search-box__input"
                />
                {keyword && (
                  <button
                    type="button"
                    className="pa-search-box__clear"
                    aria-label="清空搜索词"
                    onClick={() => {
                      setKeyword('');
                      setPage(1);
                      void loadList(1, pageSize, { keyword: '' });
                    }}
                  >
                    <X size={12} />
                  </button>
                )}
              </div>
              <button type="submit" className="wbx-btn wbx-btn--sm wbx-btn--primary" disabled={loading}>
                <Search size={12.5} />
                <span>查询</span>
              </button>
              {hasFilters && (
                <button type="button" className="wbx-btn wbx-btn--sm" disabled={loading} onClick={handleReset}>
                  <RotateCcw size={12.5} />
                  <span>重置</span>
                </button>
              )}
            </div>
          ) : (
            <div className="pa-toolbar__search">
              <button
                type="submit"
                className="wbx-btn wbx-btn--sm wbx-btn--primary"
                disabled={loading || batchTokens.length === 0}
              >
                <ListFilter size={12.5} />
                <span>{loading ? '正在核查…' : `批量查询 (${batchTokens.length})`}</span>
              </button>
              {hasFilters && (
                <button type="button" className="wbx-btn wbx-btn--sm" disabled={loading} onClick={handleReset}>
                  <RotateCcw size={12.5} />
                  <span>清空</span>
                </button>
              )}
            </div>
          )}
        </form>

        {/* 批量名单输入区（对齐蓝橙 ra-batch-card） */}
        {queryMode === 'batch' && (
          <div className="ra-batch-card">
            <div className="ra-batch-card__head">
              <span className="ra-batch-card__title">
                批量名单核查
                <small>{spec.batchHint}</small>
              </span>
              <span className="pa-badge pa-badge--range tabular-nums">已识别 {batchTokens.length} 条</span>
            </div>
            <textarea
              rows={4}
              value={batchText}
              onChange={e => setBatchText(e.target.value)}
              placeholder={spec.batchPlaceholder}
              className="ra-batch-card__textarea"
            />
            {batchStats && batchStats.unmatchedQueries.length > 0 && (
              <div className="ra-batch-card__miss">
                <span>
                  未命中名单（{batchStats.unmatchedQueries.length} 条）：
                  {batchStats.unmatchedQueries.slice(0, 12).join('、')}
                  {batchStats.unmatchedQueries.length > 12 ? '…' : ''}
                </span>
                <button
                  type="button"
                  className="wbx-btn wbx-btn--sm"
                  onClick={() => handleCopy(batchStats.unmatchedQueries.join('\n'), 'unmatched')}
                >
                  {copiedKey === 'unmatched' ? <Check size={12} /> : <Copy size={12} />}
                  <span>{copiedKey === 'unmatched' ? '已复制' : '复制未命中'}</span>
                </button>
              </div>
            )}
          </div>
        )}

        {/* 错误与鉴权提示 */}
        {error && (
          <div className="pa-alert is-error" role="alert">
            <span className="pa-alert__text">
              <AlertCircle size={14} />
              <span>{error}</span>
            </span>
            {authRequired && onRequestFengshenLogin && (
              <button
                type="button"
                className="wbx-btn wbx-btn--sm wbx-btn--primary"
                onClick={onRequestFengshenLogin}
              >
                <KeyRound size={12.5} />
                <span>登录风神</span>
              </button>
            )}
          </div>
        )}

        {/* 成功提示 */}
        {notice && (
          <div className="pa-alert is-success" role="status">
            <span className="pa-alert__text">
              <Check size={14} />
              <span>{notice}</span>
            </span>
          </div>
        )}

        {/* 20,000 行全量扫描截断提示 */}
        {result?.truncated && (
          <div className="pa-alert is-error" role="status">
            <span className="pa-alert__text">
              <AlertCircle size={14} />
              <span>
                当前条件下风神总记录超过 20,000 行安全上限，已基于前 20,000 行进行筛选/导出；建议缩小日期范围或使用「数据采集 → 风神数据」进行全量下载。
              </span>
            </span>
          </div>
        )}

        {/* 数据表（对齐蓝橙 pa-table-wrap / pa-table） */}
        <div className="pa-table-wrap">
          {loading ? (
            <div className="p-4">
              <SkeletonRows rows={7} />
            </div>
          ) : !result || result.rows.length === 0 ? (
            <div className="py-12 px-4 text-center text-[13px] text-[var(--wbx-text-subtle)]">
              {queryMode === 'batch' && !batchStats
                ? '请在上方粘贴待核查名单后点击「批量查询」。'
                : '当前筛选条件下暂无匹配记录（总行数 0）。'}
            </div>
          ) : (
            <table className="pa-table">
              <thead>
                <tr>
                  {result.columns.map(col => (
                    <th key={col.key} className={col.amount ? 'text-right' : undefined}>
                      {col.label}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {result.rows.map((row, rowIdx) => (
                  <tr key={rowIdx}>
                    {result.columns.map(col => {
                      const raw = row[col.key] || '';
                      const cellKey = `${rowIdx}:${col.key}`;
                      if (col.copyable && raw && raw !== '-') {
                        return (
                          <td key={col.key}>
                            <button
                              type="button"
                              onClick={() => handleCopy(raw, cellKey)}
                              title="点击复制"
                              className="inline-flex items-center gap-1 text-left hover:text-[var(--wbx-primary)] cursor-pointer transition-colors"
                            >
                              <span className="tabular-nums">{raw}</span>
                              {copiedKey === cellKey ? (
                                <Check size={11.5} className="text-[var(--wbx-success)] shrink-0" />
                              ) : (
                                <Copy size={11} className="opacity-35 hover:opacity-80 shrink-0" />
                              )}
                            </button>
                          </td>
                        );
                      }
                      if (col.amount) {
                        return (
                          <td key={col.key} className="text-right tabular-nums font-medium">
                            {raw || '-'}
                          </td>
                        );
                      }
                      if (col.badge && raw && raw !== '-') {
                        return (
                          <td key={col.key}>
                            <span className="pa-badge pa-badge--range">{raw}</span>
                          </td>
                        );
                      }
                      return (
                        <td key={col.key} className="whitespace-pre-wrap break-words max-w-[260px]">
                          {raw || '-'}
                        </td>
                      );
                    })}
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>

        {/* 分页底栏（对齐蓝橙 pa-footer） */}
        {queryMode === 'filter' && (
          <footer className="pa-footer">
            <div className="pa-footer__meta tabular-nums">
              <span>
                共 <strong>{total.toLocaleString()}</strong> 条记录
                {result?.summary?.rawRows !== undefined && result.summary.rawRows > total && (
                  <>（原始 {result.summary.rawRows.toLocaleString()} 条）</>
                )}
              </span>
              <label className="pa-footer__size">
                <span>每页</span>
                <select
                  value={pageSize}
                  onChange={e => {
                    const nextSize = Number(e.target.value);
                    setPageSize(nextSize);
                    setPage(1);
                    void loadList(1, nextSize);
                  }}
                >
                  <option value={20}>20 条</option>
                  <option value={50}>50 条</option>
                  <option value={100}>100 条</option>
                </select>
              </label>
            </div>

            <div className="pa-footer__nav">
              <button
                type="button"
                className="wbx-btn wbx-btn--sm"
                disabled={loading || page <= 1}
                onClick={() => {
                  const next = Math.max(1, page - 1);
                  setPage(next);
                  void loadList(next, pageSize);
                }}
              >
                上一页
              </button>
              <span className="pa-footer__page tabular-nums">
                第 {page} / {totalPages} 页
              </span>
              <button
                type="button"
                className="wbx-btn wbx-btn--sm"
                disabled={loading || page >= totalPages}
                onClick={() => {
                  const next = Math.min(totalPages, page + 1);
                  setPage(next);
                  void loadList(next, pageSize);
                }}
              >
                下一页
              </button>
            </div>
          </footer>
        )}
      </div>
    </section>
  );
}
