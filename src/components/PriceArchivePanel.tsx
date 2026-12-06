import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  AlertCircle,
  Building2,
  CalendarRange,
  Check,
  Copy,
  Database,
  Download,
  KeyRound,
  Loader2,
  RefreshCw,
  RotateCcw,
  Search,
  Tag,
  X,
} from 'lucide-react';
import { WorkbenchDatePicker } from './WorkbenchDatePicker';
import { SkeletonRows } from './SkeletonRows';
import { saveDownloadBlob } from '../lib/outputDownload';

interface PriceArchiveItem {
  id: number | string;
  priceDate?: string;
  settlementCycle?: string;
  projectCode?: string;
  projectName?: string;
  cityId?: string | number;
  cityName?: string;
  zoneName?: string;
  pointName?: string;
  realName?: string;
  idCard?: string;
  riderId?: string;
  price?: number | string | null;
  sourceTypeName?: string;
  updatedAt?: string;
}

interface FilterOptionCity {
  id: string;
  name: string;
}

interface FilterOptionProject {
  code: string;
  name: string;
}

interface PriceArchivePanelProps {
  apiFetch: (url: string, init?: RequestInit) => Promise<Response>;
  active?: boolean;
}

function defaultPrevMonth(): string {
  const now = new Date();
  const prev = new Date(now.getFullYear(), now.getMonth() - 1, 1);
  return `${prev.getFullYear()}-${String(prev.getMonth() + 1).padStart(2, '0')}`;
}

function formatPrice(val: number | string | null | undefined): string {
  if (val === null || val === undefined || val === '') return '—';
  const n = Number(val);
  if (Number.isFinite(n)) {
    return Number.isInteger(n) ? `${n}` : n.toFixed(2).replace(/\.?0+$/, '');
  }
  return String(val);
}

export function PriceArchivePanel({ apiFetch, active = true }: PriceArchivePanelProps) {
  const [month, setMonth] = useState(defaultPrevMonth);
  const [cityId, setCityId] = useState('');
  const [projectCode, setProjectCode] = useState('');
  const [settlementCycle, setSettlementCycle] = useState('');
  const [keyword, setKeyword] = useState('');

  const [cities, setCities] = useState<FilterOptionCity[]>([]);
  const [projects, setProjects] = useState<FilterOptionProject[]>([]);

  const [items, setItems] = useState<PriceArchiveItem[]>([]);
  const [total, setTotal] = useState(0);
  const [dateRangeText, setDateRangeText] = useState('');
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);

  const [loading, setLoading] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [error, setError] = useState('');
  const [needsAuth, setNeedsAuth] = useState(false);
  const [notice, setNotice] = useState('');
  const [copiedId, setCopiedId] = useState('');

  const loadedOnceRef = useRef(false);
  const optionsLoadedRef = useRef(false);

  const loadOptions = useCallback(async () => {
    if (optionsLoadedRef.current) return;
    try {
      const res = await apiFetch('/api/parttime/price-archive/options', { cache: 'no-store' });
      if (!res.ok) return;
      const data = await res.json();
      if (Array.isArray(data.cities)) setCities(data.cities);
      if (Array.isArray(data.projects)) setProjects(data.projects);
      optionsLoadedRef.current = true;
    } catch {
      /* ignore optional dropdown load error */
    }
  }, [apiFetch]);

  const loadList = useCallback(
    async (
      targetPage = page,
      targetSize = pageSize,
      overrides?: {
        month?: string;
        cityId?: string;
        projectCode?: string;
        settlementCycle?: string;
        keyword?: string;
      },
    ) => {
      setLoading(true);
      setError('');
      setNeedsAuth(false);
      try {
        const m = overrides?.month ?? month;
        const cid = overrides?.cityId ?? cityId;
        const pcode = overrides?.projectCode ?? projectCode;
        const cycle = overrides?.settlementCycle ?? settlementCycle;
        const kw = overrides?.keyword ?? keyword;

        const qs = new URLSearchParams();
        if (m) qs.set('month', m);
        if (cid) qs.set('city_id', cid);
        if (pcode) qs.set('project_code', pcode);
        if (cycle) qs.set('settlement_cycle', cycle);
        if (kw.trim()) qs.set('keyword', kw.trim());
        qs.set('page', String(targetPage));
        qs.set('page_size', String(targetSize));

        const res = await apiFetch(`/api/parttime/price-archive/list?${qs.toString()}`, {
          cache: 'no-store',
        });
        if (res.status === 401) {
          setNeedsAuth(true);
          const errData = await res.json().catch(() => ({}));
          setError(typeof errData.detail === 'string' ? errData.detail : '蓝橙登录已失效，请先完成登录');
          setItems([]);
          setTotal(0);
          return;
        }
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          throw new Error(typeof data.detail === 'string' ? data.detail : '查询兼职价格档案失败');
        }
        setItems(Array.isArray(data.items) ? data.items : []);
        setTotal(Number(data.total || 0));
        if (data.start_date && data.end_date) {
          setDateRangeText(`${data.start_date} 至 ${data.end_date}`);
        }
        loadedOnceRef.current = true;
      } catch (err) {
        setError(err instanceof Error ? err.message : '查询兼职价格档案失败');
      } finally {
        setLoading(false);
      }
    },
    [apiFetch, cityId, keyword, month, page, pageSize, projectCode, settlementCycle],
  );

  useEffect(() => {
    if (!active) return;
    void loadOptions();
    if (!loadedOnceRef.current) {
      void loadList(1, pageSize);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active]);

  const handleSearch = (e?: React.FormEvent) => {
    e?.preventDefault();
    setPage(1);
    void loadList(1, pageSize);
  };

  const handleReset = () => {
    const defMonth = defaultPrevMonth();
    setMonth(defMonth);
    setCityId('');
    setProjectCode('');
    setSettlementCycle('');
    setKeyword('');
    setPage(1);
    void loadList(1, pageSize, {
      month: defMonth,
      cityId: '',
      projectCode: '',
      settlementCycle: '',
      keyword: '',
    });
  };

  const handleCopyText = async (text: string) => {
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      setCopiedId(text);
      window.setTimeout(() => setCopiedId(prev => (prev === text ? '' : prev)), 1600);
    } catch {
      /* ignore clipboard denial */
    }
  };

  const handleExport = async () => {
    if (exporting) return;
    setExporting(true);
    setError('');
    setNotice('');
    try {
      const cityName = cities.find(c => c.id === cityId)?.name || '';
      const res = await apiFetch('/api/parttime/price-archive/export', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          month,
          city_id: cityId,
          city_name: cityName,
          project_code: projectCode,
          settlement_cycle: settlementCycle,
          keyword: keyword.trim(),
        }),
        signal: AbortSignal.timeout(180000),
      });
      if (res.status === 401) {
        setNeedsAuth(true);
        const errData = await res.json().catch(() => ({}));
        throw new Error(typeof errData.detail === 'string' ? errData.detail : '蓝橙登录已失效，请先完成登录');
      }
      if (!res.ok) {
        const errData = await res.json().catch(() => ({}));
        throw new Error(typeof errData.detail === 'string' ? errData.detail : '导出兼职价格档案失败');
      }
      const blob = await res.blob();
      const cd = res.headers.get('content-disposition') || '';
      const utf8Match = cd.match(/filename\*=UTF-8''([^;]+)/i);
      const fallbackName = `兼职价格档案_${month || '全部'}${cityName ? '_' + cityName : ''}.xlsx`;
      const filename = utf8Match ? decodeURIComponent(utf8Match[1]) : fallbackName;
      saveDownloadBlob(blob, filename);
      setNotice(`已导出：${filename}`);
      window.setTimeout(() => setNotice(''), 4000);
    } catch (err) {
      setError(err instanceof Error ? err.message : '导出兼职价格档案失败');
    } finally {
      setExporting(false);
    }
  };

  const totalPages = Math.max(1, Math.ceil(total / pageSize));
  const selectedCityName = cities.find(c => c.id === cityId)?.name || '全部城市';
  const selectedProjectName = projects.find(p => p.code === projectCode)?.name || '全部项目';
  const hasFilters = Boolean(cityId || projectCode || settlementCycle || keyword.trim());

  return (
    <section className="pa-page" aria-label="兼职价格档案">
      <div className="wbx-card pa-shell">
        {/* 顶栏 */}
        <header className="pa-header">
          <div className="pa-header__lead">
            <span className="pa-header__icon" aria-hidden="true">
              <Tag size={17} />
            </span>
            <div className="pa-header__titles">
              <div className="pa-header__title-row">
                <h2>兼职价格档案</h2>
                <span className="pa-badge pa-badge--source">蓝橙实时直连</span>
                {dateRangeText && (
                  <span className="pa-badge pa-badge--range tabular-nums">
                    <CalendarRange size={11.5} aria-hidden="true" />
                    <span>{dateRangeText}</span>
                  </span>
                )}
              </div>
              <p>按月份精准检索骑手每日单价，支持按当前筛选条件全量导出标准 Excel 档案</p>
            </div>
          </div>

          <div className="pa-header__actions">
            <button
              type="button"
              className="wbx-btn wbx-btn--sm"
              disabled={loading}
              onClick={() => void loadList(page, pageSize)}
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

        {/* 轻量摘要指标条 */}
        <div className="pa-kpi-strip">
          <div className="pa-kpi">
            <span className="pa-kpi__icon is-primary" aria-hidden="true">
              <Database size={14} />
            </span>
            <div>
              <div className="pa-kpi__label">匹配记录</div>
              <div className="pa-kpi__value tabular-nums">
                {total.toLocaleString()}
                <small>条</small>
              </div>
            </div>
          </div>
          <div className="pa-kpi">
            <span className="pa-kpi__icon is-accent" aria-hidden="true">
              <CalendarRange size={14} />
            </span>
            <div>
              <div className="pa-kpi__label">查询月份</div>
              <div className="pa-kpi__value tabular-nums">
                {month || '未指定'}
                <small>{settlementCycle || '全部周期'}</small>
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

        {/* 精致筛选工具栏 */}
        <form onSubmit={handleSearch} className="pa-toolbar">
          <div className="pa-toolbar__group">
            <WorkbenchDatePicker
              mode="month"
              compact
              prefixLabel="月份"
              placeholder="选择月份"
              ariaLabel="按月份筛选兼职价格档案"
              value={month}
              onChange={next => {
                if (!next) return;
                setMonth(next);
                setPage(1);
                void loadList(1, pageSize, { month: next });
              }}
            />

            <select
              aria-label="按城市筛选"
              value={cityId}
              onChange={e => {
                const next = e.target.value;
                setCityId(next);
                setPage(1);
                void loadList(1, pageSize, { cityId: next });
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
              aria-label="按项目筛选"
              value={projectCode}
              onChange={e => {
                const next = e.target.value;
                setProjectCode(next);
                setPage(1);
                void loadList(1, pageSize, { projectCode: next });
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
              aria-label="按结算周期筛选"
              value={settlementCycle}
              onChange={e => {
                const next = e.target.value;
                setSettlementCycle(next);
                setPage(1);
                void loadList(1, pageSize, { settlementCycle: next });
              }}
              className="pa-select pa-select--sm"
            >
              <option value="">全部周期</option>
              <option value="月结">月结</option>
              <option value="半月结">半月结</option>
            </select>
          </div>

          <div className="pa-toolbar__search">
            <div className="pa-search-box">
              <Search size={13.5} className="pa-search-box__icon" aria-hidden="true" />
              <input
                type="text"
                value={keyword}
                onChange={e => setKeyword(e.target.value)}
                placeholder="搜索骑手姓名 / 风神ID / 身份证号…"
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
        </form>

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

        {/* 数据表 */}
        <div className="pa-table-wrap">
          {loading && items.length === 0 ? (
            <div className="p-3">
              <SkeletonRows rows={7} columns={8} label="正在查询蓝橙兼职价格档案" />
            </div>
          ) : (
            <table className="pa-table">
              <thead>
                <tr>
                  <th>日期</th>
                  <th>城市 / 项目</th>
                  <th>站点名称</th>
                  <th>骑手信息</th>
                  <th>风神骑手ID</th>
                  <th>身份证号</th>
                  <th className="is-num">日单价</th>
                  <th>周期</th>
                  <th>来源</th>
                </tr>
              </thead>
              <tbody>
                {items.length === 0 ? (
                  <tr>
                    <td colSpan={9} className="pa-empty-cell">
                      <div className="pa-empty">
                        <Tag size={24} />
                        <strong>当前筛选条件下暂无价格档案记录</strong>
                        <p>可切换查询月份、放宽城市/项目筛选或清空骑手关键字后重试。</p>
                      </div>
                    </td>
                  </tr>
                ) : (
                  items.map(row => {
                    const isOverdue = (row.sourceTypeName || '').includes('超期');
                    const riderIdStr = (row.riderId || '').trim();
                    const isCopied = Boolean(riderIdStr && copiedId === riderIdStr);
                    const idCardStr = (row.idCard || '').trim();
                    const isIdCardCopied = Boolean(idCardStr && copiedId === idCardStr);
                    return (
                      <tr key={String(row.id)}>
                        <td className="tabular-nums pa-cell-date">{row.priceDate || '—'}</td>
                        <td>
                          <div className="pa-cell-city">{row.cityName || '—'}</div>
                          <div className="pa-cell-sub">{row.projectName || '—'}</div>
                        </td>
                        <td>
                          <div className="pa-cell-station" title={row.pointName || ''}>
                            {row.pointName || '—'}
                          </div>
                        </td>
                        <td>
                          <span className="pa-cell-rider">{row.realName || '—'}</span>
                        </td>
                        <td className="tabular-nums">
                          {riderIdStr ? (
                            <button
                              type="button"
                              className={`pa-copy-chip${isCopied ? ' is-copied' : ''}`}
                              title="点击复制风神骑手ID"
                              onClick={() => void handleCopyText(riderIdStr)}
                            >
                              <span>{riderIdStr}</span>
                              {isCopied ? <Check size={11} /> : <Copy size={11} className="pa-copy-chip__icon" />}
                            </button>
                          ) : (
                            <span className="pa-muted">—</span>
                          )}
                        </td>
                        <td className="tabular-nums">
                          {idCardStr ? (
                            <button
                              type="button"
                              className={`pa-copy-chip pa-copy-chip--idcard${isIdCardCopied ? ' is-copied' : ''}`}
                              title="点击复制完整身份证号"
                              onClick={() => void handleCopyText(idCardStr)}
                            >
                              <span>{idCardStr}</span>
                              {isIdCardCopied ? <Check size={11} /> : <Copy size={11} className="pa-copy-chip__icon" />}
                            </button>
                          ) : (
                            <span className="pa-muted">—</span>
                          )}
                        </td>
                        <td className="is-num tabular-nums">
                          <span className="pa-price-pill">
                            <small>¥</small>
                            {formatPrice(row.price)}
                          </span>
                        </td>
                        <td>
                          <span className="pa-cycle-tag">{row.settlementCycle || '—'}</span>
                        </td>
                        <td>
                          <span className={`pa-source-tag${isOverdue ? ' is-overdue' : ''}`}>
                            {row.sourceTypeName || '常规提审'}
                          </span>
                        </td>
                      </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          )}
        </div>

        {/* 分页底栏 */}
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
      </div>
    </section>
  );
}
