import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertCircle,
  Building2,
  Check,
  Copy,
  Database,
  Download,
  KeyRound,
  ListFilter,
  Loader2,
  RefreshCw,
  RotateCcw,
  Search,
  UserCheck,
  Users,
  X,
} from 'lucide-react';
import { SkeletonRows } from './SkeletonRows';
import { saveDownloadBlob } from '../lib/outputDownload';

export interface RiderArchiveItem {
  id: string;
  projectName?: string;
  projectCode?: string;
  cityId?: string;
  cityName?: string;
  stationName?: string;
  riderId?: string;
  realName?: string;
  idCard?: string;
  phone?: string;
  entryDate?: string;
  recruitSource?: string;
  status?: string;
  riderType?: string;
  vacationWorker?: string;
  referrerIdCard?: string;
  referrerName?: string;
  leaveDate?: string;
  exitType?: string;
  updatedAt?: string;
  matchedQuery?: string;
}

interface FilterOptionCity {
  id: string;
  name: string;
}

interface FilterOptionProject {
  code: string;
  name: string;
}

interface RiderArchiveQueryPanelProps {
  apiFetch: (url: string, init?: RequestInit) => Promise<Response>;
  active?: boolean;
}

function parseBatchInput(raw: string): string[] {
  const tokens = raw
    .split(/[\r\n,，;；\t]+/)
    .map(item => item.trim())
    .filter(Boolean);
  return Array.from(new Set(tokens)).slice(0, 200);
}

export function RiderArchiveQueryPanel({ apiFetch, active = true }: RiderArchiveQueryPanelProps) {
  const [queryMode, setQueryMode] = useState<'filter' | 'batch'>('filter');
  const [cityId, setCityId] = useState('');
  const [projectCode, setProjectCode] = useState('');
  const [statusFilter, setStatusFilter] = useState('');
  const [keyword, setKeyword] = useState('');
  const [batchText, setBatchText] = useState('');

  const [cities, setCities] = useState<FilterOptionCity[]>([]);
  const [projects, setProjects] = useState<FilterOptionProject[]>([]);

  const [items, setItems] = useState<RiderArchiveItem[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);

  const [batchStats, setBatchStats] = useState<{
    queryCount: number;
    matchedQueries: string[];
    unmatchedQueries: string[];
  } | null>(null);

  const [loading, setLoading] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [error, setError] = useState('');
  const [needsAuth, setNeedsAuth] = useState(false);
  const [notice, setNotice] = useState('');
  const [copiedKey, setCopiedKey] = useState('');

  const loadedOnceRef = useRef(false);
  const optionsLoadedRef = useRef(false);

  const batchTokens = useMemo(() => parseBatchInput(batchText), [batchText]);

  const loadOptions = useCallback(async () => {
    if (optionsLoadedRef.current) return;
    try {
      const res = await apiFetch('/api/query/rider-archive/options', { cache: 'no-store' });
      if (!res.ok) return;
      const data = await res.json();
      setCities(Array.isArray(data.cities) ? data.cities : []);
      setProjects(Array.isArray(data.projects) ? data.projects : []);
      optionsLoadedRef.current = true;
    } catch {
      /* ignore */
    }
  }, [apiFetch]);

  const loadList = useCallback(
    async (
      targetPage = page,
      targetPageSize = pageSize,
      overrides?: {
        cityId?: string;
        projectCode?: string;
        statusFilter?: string;
        keyword?: string;
      },
    ) => {
      const cVal = overrides?.cityId ?? cityId;
      const pVal = overrides?.projectCode ?? projectCode;
      const sVal = overrides?.statusFilter ?? statusFilter;
      const kVal = overrides?.keyword ?? keyword;

      setLoading(true);
      setError('');
      setNeedsAuth(false);
      setBatchStats(null);
      try {
        const qs = new URLSearchParams({
          page: String(targetPage),
          page_size: String(targetPageSize),
        });
        if (cVal) qs.set('city_id', cVal);
        if (pVal) qs.set('project_code', pVal);
        if (sVal) qs.set('status', sVal);
        if (kVal.trim()) qs.set('keyword', kVal.trim());

        const res = await apiFetch(`/api/query/rider-archive/list?${qs.toString()}`, { cache: 'no-store' });
        const data = await res.json().catch(() => ({}));
        if (res.status === 401) {
          setNeedsAuth(true);
          setError(typeof data.detail === 'string' ? data.detail : '新蓝橙登录已失效，请先完成登录');
          setItems([]);
          setTotal(0);
          return;
        }
        if (!res.ok) {
          throw new Error(typeof data.detail === 'string' ? data.detail : '查询骑手档案失败');
        }
        setItems(Array.isArray(data.items) ? data.items : []);
        setTotal(Number(data.total || 0));
        setPage(Number(data.page || targetPage));
        loadedOnceRef.current = true;
        if (!optionsLoadedRef.current) {
          void loadOptions();
        }
      } catch (err) {
        setError(err instanceof Error ? err.message : '查询骑手档案失败');
      } finally {
        setLoading(false);
      }
    },
    [apiFetch, cityId, keyword, loadOptions, page, pageSize, projectCode, statusFilter],
  );

  const runBatchQuery = useCallback(async () => {
    const tokens = parseBatchInput(batchText);
    if (tokens.length === 0) {
      setError('请先粘贴需要查询的名单（支持姓名、骑手ID、身份证号或手机号，换行或逗号分隔）。');
      return;
    }
    setLoading(true);
    setError('');
    setNeedsAuth(false);
    try {
      const res = await apiFetch('/api/query/rider-archive/batch', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          queries: tokens,
          city_id: cityId,
          project_code: projectCode,
          status: statusFilter,
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (res.status === 401) {
        setNeedsAuth(true);
        setError(typeof data.detail === 'string' ? data.detail : '新蓝橙登录已失效，请先完成登录');
        setItems([]);
        setTotal(0);
        setBatchStats(null);
        return;
      }
      if (!res.ok) {
        throw new Error(typeof data.detail === 'string' ? data.detail : '批量查询骑手档案失败');
      }
      const nextItems = Array.isArray(data.items) ? data.items : [];
      setItems(nextItems);
      setTotal(Number(data.total || nextItems.length));
      setPage(1);
      setBatchStats({
        queryCount: Number(data.query_count || tokens.length),
        matchedQueries: Array.isArray(data.matched_queries) ? data.matched_queries : [],
        unmatchedQueries: Array.isArray(data.unmatched_queries) ? data.unmatched_queries : [],
      });
      loadedOnceRef.current = true;
      if (!optionsLoadedRef.current) {
        void loadOptions();
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : '批量查询骑手档案失败');
    } finally {
      setLoading(false);
    }
  }, [apiFetch, batchText, cityId, loadOptions, projectCode, statusFilter]);

  useEffect(() => {
    if (active && !loadedOnceRef.current) {
      void loadOptions();
      void loadList(1, pageSize);
    }
  }, [active, loadList, loadOptions, pageSize]);

  useEffect(() => {
    if (!notice) return;
    const t = window.setTimeout(() => setNotice(''), 3200);
    return () => window.clearTimeout(t);
  }, [notice]);

  const handleSearch = (e: React.FormEvent) => {
    e.preventDefault();
    if (queryMode === 'batch') {
      void runBatchQuery();
    } else {
      setPage(1);
      void loadList(1, pageSize);
    }
  };

  const handleReset = () => {
    setCityId('');
    setProjectCode('');
    setStatusFilter('');
    setKeyword('');
    setBatchText('');
    setBatchStats(null);
    setPage(1);
    if (queryMode === 'filter') {
      void loadList(1, pageSize, {
        cityId: '',
        projectCode: '',
        statusFilter: '',
        keyword: '',
      });
    } else {
      setItems([]);
      setTotal(0);
    }
  };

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
    if (queryMode === 'batch' && batchTokens.length === 0) {
      setError('请先输入批量查询名单后再导出。');
      return;
    }
    setExporting(true);
    setError('');
    setNeedsAuth(false);
    try {
      const cityName = cities.find(c => c.id === cityId)?.name || '';
      const res = await apiFetch('/api/query/rider-archive/export', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          mode: queryMode,
          city_id: cityId,
          city_name: cityName,
          project_code: projectCode,
          status: statusFilter,
          keyword: keyword.trim(),
          queries: queryMode === 'batch' ? batchTokens : [],
        }),
      });
      if (res.status === 401) {
        const errData = await res.json().catch(() => ({}));
        setNeedsAuth(true);
        setError(typeof errData.detail === 'string' ? errData.detail : '新蓝橙登录已失效，请先完成登录');
        return;
      }
      if (!res.ok) {
        const errData = await res.json().catch(() => ({}));
        throw new Error(typeof errData.detail === 'string' ? errData.detail : '导出骑手档案失败');
      }
      const blob = await res.blob();
      const cd = res.headers.get('Content-Disposition') || '';
      const m = cd.match(/filename\*=UTF-8''([^;]+)/i);
      const fallbackName =
        queryMode === 'batch'
          ? '骑手档案_名单查询.xlsx'
          : `骑手档案${cityName ? '_' + cityName : ''}.xlsx`;
      const filename = m ? decodeURIComponent(m[1]) : fallbackName;
      saveDownloadBlob(blob, filename);
      setNotice(`已导出 ${filename}`);
    } catch (err) {
      setError(err instanceof Error ? err.message : '导出骑手档案失败');
    } finally {
      setExporting(false);
    }
  };

  const totalPages = Math.max(1, Math.ceil(total / pageSize));
  const selectedCityName = cities.find(c => c.id === cityId)?.name || '全部城市';
  const selectedProjectName = projects.find(p => p.code === projectCode)?.name || '全部项目';
  const hasFilters = Boolean(cityId || projectCode || statusFilter || keyword.trim() || batchText.trim());

  const renderCopyChip = (value: string | undefined, key: string, title: string, extraClass = '') => {
    const clean = (value || '').trim();
    if (!clean) return <span className="pa-muted">—</span>;
    const isCopied = copiedKey === key;
    return (
      <button
        type="button"
        className={`pa-copy-chip${extraClass ? ` ${extraClass}` : ''}${isCopied ? ' is-copied' : ''}`}
        title={title}
        onClick={() => handleCopy(clean, key)}
      >
        <span>{clean}</span>
        {isCopied ? <Check size={11} /> : <Copy size={11} className="pa-copy-chip__icon" />}
      </button>
    );
  };

  return (
    <section className="pa-page" aria-label="骑手档案查询">
      <div className="wbx-card pa-shell">
        {/* 顶栏 */}
        <header className="pa-header">
          <div className="pa-header__lead">
            <span className="pa-header__icon" aria-hidden="true">
              <Users size={17} />
            </span>
            <div className="pa-header__titles">
              <div className="pa-header__title-row">
                <h2>骑手档案</h2>
                <span className="pa-badge pa-badge--source">蓝橙实时直连</span>
                <span className="pa-badge pa-badge--range">
                  {queryMode === 'batch' ? '批量名单模式' : '条件检索模式'}
                </span>
              </div>
              <p>按需检索蓝橙骑手人事档案，支持单人搜索与批量名单一键核查并导出标准 16 列 Excel</p>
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
              onClick={() => (queryMode === 'batch' ? void runBatchQuery() : void loadList(page, pageSize))}
            >
              <RefreshCw size={13} className={loading ? 'animate-spin' : ''} />
              <span>刷新</span>
            </button>
            <button
              type="button"
              className="wbx-btn wbx-btn--sm wbx-btn--primary"
              disabled={exporting || loading}
              onClick={() => void handleExport()}
            >
              {exporting ? <Loader2 size={13} className="animate-spin" /> : <Download size={13} />}
              <span>{exporting ? '正在导出…' : '导出 Excel'}</span>
            </button>
          </div>
        </header>

        {/* 摘要指标条 */}
        <div className="pa-kpi-strip">
          <div className="pa-kpi">
            <span className="pa-kpi__icon is-primary" aria-hidden="true">
              <Database size={14} />
            </span>
            <div>
              <div className="pa-kpi__label">匹配档案</div>
              <div className="pa-kpi__value tabular-nums">
                {total.toLocaleString()}
                <small>条</small>
              </div>
            </div>
          </div>
          <div className="pa-kpi">
            <span className="pa-kpi__icon is-accent" aria-hidden="true">
              <UserCheck size={14} />
            </span>
            <div>
              <div className="pa-kpi__label">{queryMode === 'batch' ? '名单命中统计' : '在职状态筛选'}</div>
              <div className="pa-kpi__value tabular-nums">
                {queryMode === 'batch'
                  ? batchStats
                    ? `${batchStats.matchedQueries.length} / ${batchStats.queryCount}`
                    : `${batchTokens.length} 个待查`
                  : statusFilter === '1'
                    ? '在职'
                    : statusFilter === '2'
                      ? '离职'
                      : '全部状态'}
                {queryMode === 'batch' && batchStats && batchStats.unmatchedQueries.length > 0 && (
                  <small>未命中 {batchStats.unmatchedQueries.length}</small>
                )}
              </div>
            </div>
          </div>
          <div className="pa-kpi">
            <span className="pa-kpi__icon is-neutral" aria-hidden="true">
              <Building2 size={14} />
            </span>
            <div>
              <div className="pa-kpi__label">城市与项目范围</div>
              <div className="pa-kpi__value">
                {selectedCityName}
                <small>· {selectedProjectName}</small>
              </div>
            </div>
          </div>
        </div>

        {/* 筛选与搜索工具栏 */}
        <form onSubmit={handleSearch} className="pa-toolbar">
          <div className="pa-toolbar__group">
            <select
              aria-label="按项目筛选"
              value={projectCode}
              onChange={e => {
                const next = e.target.value;
                setProjectCode(next);
                if (queryMode === 'filter') {
                  setPage(1);
                  void loadList(1, pageSize, { projectCode: next });
                }
              }}
              className="pa-select"
            >
              <option value="">全部项目</option>
              {projects.map(p => (
                <option key={p.code} value={p.code}>
                  {p.name}
                </option>
              ))}
            </select>

            <select
              aria-label="按城市筛选"
              value={cityId}
              onChange={e => {
                const next = e.target.value;
                setCityId(next);
                if (queryMode === 'filter') {
                  setPage(1);
                  void loadList(1, pageSize, { cityId: next });
                }
              }}
              className="pa-select"
            >
              <option value="">全部城市</option>
              {cities.map(c => (
                <option key={c.id} value={c.id}>
                  {c.name}
                </option>
              ))}
            </select>

            <select
              aria-label="按在职状态筛选"
              value={statusFilter}
              onChange={e => {
                const next = e.target.value;
                setStatusFilter(next);
                if (queryMode === 'filter') {
                  setPage(1);
                  void loadList(1, pageSize, { statusFilter: next });
                }
              }}
              className="pa-select pa-select--sm"
            >
              <option value="">全部状态</option>
              <option value="1">在职</option>
              <option value="2">离职</option>
            </select>
          </div>

          {queryMode === 'filter' ? (
            <div className="pa-toolbar__search">
              <div className="pa-search-box ra-search-box">
                <Search size={13.5} className="pa-search-box__icon" aria-hidden="true" />
                <input
                  type="text"
                  value={keyword}
                  onChange={e => setKeyword(e.target.value)}
                  placeholder="搜索姓名 / 骑手ID / 身份证号 / 手机号…"
                  aria-label="搜索姓名、骑手ID、身份证号或手机号"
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
                <span>{loading ? '正在查询…' : `批量查询 (${batchTokens.length})`}</span>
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

        {/* 批量名单输入区 */}
        {queryMode === 'batch' && (
          <div className="ra-batch-card">
            <div className="ra-batch-card__head">
              <span className="ra-batch-card__title">
                批量名单核查
                <small>支持粘贴姓名、骑手ID、身份证号或手机号（换行 / 逗号 / 分号分隔，单次最多 200 条）</small>
              </span>
              <span className="pa-badge pa-badge--range tabular-nums">已识别 {batchTokens.length} 条</span>
            </div>
            <textarea
              rows={4}
              value={batchText}
              onChange={e => setBatchText(e.target.value)}
              placeholder={'每行粘贴一个姓名、骑手ID、身份证号或手机号，例如：\n张三\n100028341\n440101199001011234'}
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

        {error && (
          <div className="pa-alert is-error" role="alert">
            <span className="pa-alert__text">
              <AlertCircle size={14} />
              <span>{error}</span>
            </span>
            {needsAuth && (
              <button
                type="button"
                className="wbx-btn wbx-btn--sm wbx-btn--primary"
                onClick={() =>
                  window.dispatchEvent(new CustomEvent('workbench:connections', { detail: 'lanorange_mdr' }))
                }
              >
                <KeyRound size={12.5} />
                <span>登录蓝橙</span>
              </button>
            )}
          </div>
        )}

        {notice && (
          <div className="pa-alert is-success" role="status">
            <span className="pa-alert__text">
              <Check size={14} />
              <span>{notice}</span>
            </span>
          </div>
        )}

        {/* 16 列标准数据表 */}
        <div className="pa-table-wrap ra-table-wrap">
          {loading && items.length === 0 ? (
            <div className="p-3">
              <SkeletonRows rows={7} columns={10} label="正在查询蓝橙骑手档案" />
            </div>
          ) : (
            <table className="pa-table ra-table">
              <thead>
                <tr>
                  <th>项目</th>
                  <th>城市</th>
                  <th>站点</th>
                  <th>骑手ID</th>
                  <th>姓名</th>
                  <th>身份证号</th>
                  <th>手机号</th>
                  <th>入职日期</th>
                  <th>招聘来源</th>
                  <th>在职状态</th>
                  <th>骑手类型</th>
                  <th>是否寒暑假工</th>
                  <th>推荐人身份证号</th>
                  <th>推荐人/招聘人</th>
                  <th>离职日期</th>
                  <th>解除合作类别</th>
                </tr>
              </thead>
              <tbody>
                {items.length === 0 ? (
                  <tr>
                    <td colSpan={16} className="pa-empty-cell">
                      <div className="pa-empty">
                        <Users size={24} />
                        <strong>
                          {queryMode === 'batch' ? '粘贴名单后点击「批量查询」' : '当前筛选条件下暂无骑手档案'}
                        </strong>
                        <p>
                          {queryMode === 'batch'
                            ? '系统将逐条检索蓝橙骑手档案并汇总匹配结果，无需导出全量数据。'
                            : '可更换搜索关键词、调整项目/城市/在职状态筛选，或点击重置查看。'}
                        </p>
                      </div>
                    </td>
                  </tr>
                ) : (
                  items.map((row, index) => {
                    const rowKey = `${row.id || row.riderId || row.idCard || index}-${index}`;
                    const isActiveStatus = row.status === '在职';
                    const isVacation = row.vacationWorker === '是';
                    return (
                      <tr key={rowKey}>
                        <td className="ra-cell-nowrap">
                          {row.projectName ? (
                            <span className="pa-cycle-tag">{row.projectName}</span>
                          ) : (
                            <span className="pa-muted">—</span>
                          )}
                        </td>
                        <td className="pa-cell-city">{row.cityName || '—'}</td>
                        <td>
                          <div className="pa-cell-station" title={row.stationName || ''}>
                            {row.stationName || '—'}
                          </div>
                        </td>
                        <td className="tabular-nums ra-cell-nowrap">
                          {renderCopyChip(row.riderId, `rid:${rowKey}`, '点击复制骑手ID')}
                        </td>
                        <td className="pa-cell-rider">{row.realName || '—'}</td>
                        <td className="tabular-nums ra-cell-nowrap">
                          {renderCopyChip(row.idCard, `idc:${rowKey}`, '点击复制完整身份证号', 'pa-copy-chip--idcard')}
                        </td>
                        <td className="tabular-nums ra-cell-nowrap">
                          {renderCopyChip(row.phone, `mob:${rowKey}`, '点击复制手机号')}
                        </td>
                        <td className="tabular-nums pa-cell-date">{row.entryDate || '—'}</td>
                        <td className="ra-cell-nowrap">{row.recruitSource || <span className="pa-muted">—</span>}</td>
                        <td className="ra-cell-nowrap">
                          {row.status ? (
                            <span className={`ra-status-tag ${isActiveStatus ? 'is-active' : 'is-left'}`}>
                              {row.status}
                            </span>
                          ) : (
                            <span className="pa-muted">—</span>
                          )}
                        </td>
                        <td className="ra-cell-nowrap">
                          {row.riderType ? (
                            <span className="pa-source-tag">{row.riderType}</span>
                          ) : (
                            <span className="pa-muted">—</span>
                          )}
                        </td>
                        <td className="ra-cell-nowrap">
                          {row.vacationWorker ? (
                            <span className={`ra-bool-tag${isVacation ? ' is-yes' : ''}`}>
                              {row.vacationWorker}
                            </span>
                          ) : (
                            <span className="pa-muted">—</span>
                          )}
                        </td>
                        <td className="tabular-nums ra-cell-nowrap">
                          {renderCopyChip(row.referrerIdCard, `ref:${rowKey}`, '点击复制推荐人身份证号', 'pa-copy-chip--idcard')}
                        </td>
                        <td className="ra-cell-nowrap">{row.referrerName || <span className="pa-muted">—</span>}</td>
                        <td className="tabular-nums pa-cell-date">{row.leaveDate || '—'}</td>
                        <td className="ra-cell-nowrap">{row.exitType || <span className="pa-muted">—</span>}</td>
                      </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          )}
        </div>

        {/* 分页底栏 */}
        {queryMode === 'filter' && (
          <footer className="pa-footer">
            <div className="pa-footer__meta tabular-nums">
              <span>
                共 <strong>{total.toLocaleString()}</strong> 条记录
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
