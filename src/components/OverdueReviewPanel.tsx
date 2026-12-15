import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertCircle,
  CalendarClock,
  CalendarRange,
  Check,
  Download,
  Eye,
  KeyRound,
  Loader2,
  RefreshCw,
  RotateCcw,
  Search,
  UsersRound,
  X,
} from 'lucide-react';
import { WorkbenchDrawer } from './WorkbenchDrawer';
import { WorkbenchDatePicker } from './WorkbenchDatePicker';
import { SkeletonRows } from './SkeletonRows';
import { saveDownloadBlob } from '../lib/outputDownload';

interface OverdueItem {
  id: number;
  priceMonth?: string;
  projectCode?: string;
  projectName?: string;
  cityId?: string;
  cityName?: string;
  settlementCycle?: string;
  segmentStart?: string;
  segmentEnd?: string;
  segmentLabel?: string;
  riderCount?: number;
  flowStatus?: number;
  flowStatusName?: string;
  approvalNo?: string;
  submitTime?: string;
  endTime?: string;
  originatorName?: string;
  createdAt?: string;
}

interface OverdueRider {
  archiveId?: number;
  archiveNo?: string;
  riderId?: string;
  realName?: string;
  mobile?: string;
  idCard?: string;
  zoneName?: string;
  pointName?: string;
  prevPrice?: number | string | null;
  remark?: string;
  dayPrices?: Record<string, number | string | null>;
}

interface OverdueDetailData {
  overdue: OverdueItem;
  dates: string[];
  riders: OverdueRider[];
}

const DEFAULT_SETTLEMENT_CYCLES = ['月结', '半月结', '周结', '日结'] as const;

function mergeSettlementCycles(...groups: Array<readonly string[] | undefined>): string[] {
  const result: string[] = [];
  const seen = new Set<string>();
  for (const group of [DEFAULT_SETTLEMENT_CYCLES, ...groups]) {
    if (!group) continue;
    for (const raw of group) {
      const val = String(raw || '').trim();
      if (val && !seen.has(val)) {
        seen.add(val);
        result.push(val);
      }
    }
  }
  return result;
}

interface FilterOptionCity {
  id: string;
  name: string;
}

interface OverdueReviewPanelProps {
  apiFetch: (url: string, init?: RequestInit) => Promise<Response>;
  active?: boolean;
}

function formatIsoShort(value?: string): string {
  if (!value) return '—';
  return value.replace('T', ' ').slice(0, 16);
}

function statusPillClass(status?: number, name?: string): string {
  const text = String(name || '');
  if (status === 2 || text.includes('通过')) return 'wbx-pill wbx-pill--success';
  if (status === 3 || status === 4 || text.includes('驳回') || text.includes('拒绝') || text.includes('撤')) {
    return 'wbx-pill wbx-pill--danger';
  }
  return 'wbx-pill wbx-pill--warn';
}

function parseFilenameFromDisposition(disposition: string | null, fallback: string): string {
  if (!disposition) return fallback;
  const utf8Match = /filename\*=UTF-8''([^;]+)/i.exec(disposition);
  if (utf8Match?.[1]) {
    try {
      return decodeURIComponent(utf8Match[1].trim());
    } catch {
      // Fallback below
    }
  }
  const plainMatch = /filename="?([^";]+)"?/i.exec(disposition);
  return plainMatch?.[1]?.trim() || fallback;
}

export function OverdueReviewPanel({ apiFetch, active = true }: OverdueReviewPanelProps) {
  const apiRef = useRef(apiFetch);
  apiRef.current = apiFetch;

  const [items, setItems] = useState<OverdueItem[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [pageSize] = useState(20);
  const [month, setMonth] = useState('');
  const [cityFilter, setCityFilter] = useState('');
  const [settlementCycle, setSettlementCycle] = useState('');
  const [keyword, setKeyword] = useState('');
  const [statusFilter, setStatusFilter] = useState('');
  const [cities, setCities] = useState<FilterOptionCity[]>([]);
  const [settlementCycles, setSettlementCycles] = useState<string[]>([...DEFAULT_SETTLEMENT_CYCLES]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [needsAuth, setNeedsAuth] = useState(false);
  const optionsLoadedRef = useRef(false);

  const [selectedIds, setSelectedIds] = useState<number[]>([]);
  const [exporting, setExporting] = useState(false);
  const [exportingId, setExportingId] = useState<number | null>(null);
  const [notice, setNotice] = useState<{ type: 'success' | 'error'; text: string } | null>(null);

  const [detailOpen, setDetailOpen] = useState(false);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState('');
  const [detailData, setDetailData] = useState<OverdueDetailData | null>(null);
  const [riderSearch, setRiderSearch] = useState('');

  const pushNotice = useCallback((type: 'success' | 'error', text: string) => {
    setNotice({ type, text });
    window.setTimeout(() => {
      setNotice(prev => (prev && prev.text === text ? null : prev));
    }, 4000);
  }, []);

  const loadOptions = useCallback(async () => {
    if (optionsLoadedRef.current) return;
    try {
      const res = await apiRef.current('/api/parttime/overdue-review/options', { cache: 'no-store' });
      if (!res.ok) return;
      const data = await res.json();
      if (Array.isArray(data.cities)) setCities(data.cities);
      if (Array.isArray(data.settlement_cycles)) {
        setSettlementCycles(prev => mergeSettlementCycles(prev, data.settlement_cycles));
      }
      optionsLoadedRef.current = true;
    } catch {
      /* ignore optional dropdown load error */
    }
  }, []);

  const loadList = useCallback(
    async (
      targetPage = page,
      overrides?: {
        month?: string;
        city?: string;
        settlementCycle?: string;
        status?: string;
        keyword?: string;
      },
    ) => {
      setLoading(true);
      setError('');
      setNeedsAuth(false);
      try {
        const m = (overrides?.month ?? month).trim();
        const c = (overrides?.city ?? cityFilter).trim();
        const cyc = (overrides?.settlementCycle ?? settlementCycle).trim();
        const st = (overrides?.status ?? statusFilter).trim();
        const kw = (overrides?.keyword ?? keyword).trim();

        const params = new URLSearchParams({
          page: String(targetPage),
          page_size: String(pageSize),
        });
        if (m) params.set('month', m);
        if (c) params.set('city', c);
        if (cyc) params.set('settlement_cycle', cyc);
        if (kw) params.set('keyword', kw);
        if (st) params.set('status', st);

        const res = await apiRef.current(`/api/parttime/overdue-review/list?${params}`, {
          cache: 'no-store',
          signal: AbortSignal.timeout(25000),
        });
        const data = await res.json().catch(() => ({}));
        if (res.status === 401) {
          setNeedsAuth(true);
          setError(typeof data.detail === 'string' ? data.detail : '蓝橙登录已失效，请先完成蓝橙登录认证');
          setItems([]);
          setTotal(0);
          return;
        }
        if (!res.ok) {
          throw new Error(typeof data.detail === 'string' ? data.detail : '加载超期提审列表失败');
        }
        const nextItems: OverdueItem[] = Array.isArray(data.items) ? data.items : [];
        setItems(nextItems);
        setTotal(Number(data.total) || 0);
        const itemCycles = nextItems
          .map(it => String(it.settlementCycle || '').trim())
          .filter(Boolean);
        const serverCycles = Array.isArray(data.settlement_cycles) ? data.settlement_cycles : [];
        if (itemCycles.length || serverCycles.length) {
          setSettlementCycles(prev => mergeSettlementCycles(prev, serverCycles, itemCycles));
        }
      } catch (err) {
        setError(err instanceof Error ? err.message : '加载超期提审列表失败');
      } finally {
        setLoading(false);
      }
    },
    [page, pageSize, month, cityFilter, settlementCycle, keyword, statusFilter],
  );

  const lastQueryKeyRef = useRef<string>('');
  useEffect(() => {
    if (!active) return;
    void loadOptions();
    const queryKey = `${page}|${month}|${cityFilter}|${settlementCycle}|${statusFilter}`;
    if (lastQueryKeyRef.current === queryKey) return;
    lastQueryKeyRef.current = queryKey;
    void loadList(page);
  }, [active, page, month, cityFilter, settlementCycle, statusFilter, loadList, loadOptions]);

  const openDetail = useCallback(async (item: OverdueItem) => {
    setDetailOpen(true);
    setDetailLoading(true);
    setDetailError('');
    setDetailData({ overdue: item, dates: [], riders: [] });
    setRiderSearch('');
    try {
      const res = await apiRef.current(`/api/parttime/overdue-review/${item.id}`, {
        cache: 'no-store',
        signal: AbortSignal.timeout(20000),
      });
      const data = await res.json().catch(() => ({}));
      if (res.status === 401) {
        setNeedsAuth(true);
        throw new Error(typeof data.detail === 'string' ? data.detail : '蓝橙登录已失效，请先重新登录');
      }
      if (!res.ok) {
        throw new Error(typeof data.detail === 'string' ? data.detail : '加载超期提审详情失败');
      }
      setDetailData({
        overdue: data.overdue || item,
        dates: Array.isArray(data.dates) ? data.dates : [],
        riders: Array.isArray(data.riders) ? data.riders : [],
      });
    } catch (err) {
      setDetailError(err instanceof Error ? err.message : '加载超期提审详情失败');
    } finally {
      setDetailLoading(false);
    }
  }, []);

  const exportVertical = useCallback(
    async (ids: number[], singleId?: number) => {
      const isByFilter = ids.length === 0 && singleId == null;
      if (isByFilter && total === 0) return;
      if (singleId != null) setExportingId(singleId);
      else setExporting(true);
      try {
        const payload = isByFilter
          ? {
              month: month.trim(),
              city: cityFilter.trim(),
              settlement_cycle: settlementCycle.trim(),
              status: statusFilter.trim(),
              keyword: keyword.trim(),
            }
          : { ids };
        const res = await apiRef.current('/api/parttime/overdue-review/export', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
          signal: AbortSignal.timeout(180000),
        });
        if (res.status === 401) {
          setNeedsAuth(true);
          const data = await res.json().catch(() => ({}));
          throw new Error(typeof data.detail === 'string' ? data.detail : '蓝橙登录已失效，请先重新登录');
        }
        if (!res.ok) {
          const data = await res.json().catch(() => ({}));
          throw new Error(typeof data.detail === 'string' ? data.detail : '导出纵向日价表失败');
        }
        const blob = await res.blob();
        const filename = parseFilenameFromDisposition(
          res.headers.get('content-disposition'),
          isByFilter
            ? `超期提审日价_按筛选导出.xlsx`
            : `超期提审日价_${ids.length === 1 ? ids[0] : `${ids.length}单`}.xlsx`,
        );
        saveDownloadBlob(blob, filename);
        pushNotice('success', `已导出纵向日价表：${filename}`);
      } catch (err) {
        pushNotice('error', err instanceof Error ? err.message : '导出纵向日价表失败');
      } finally {
        if (singleId != null) setExportingId(null);
        else setExporting(false);
      }
    },
    [pushNotice, total, month, cityFilter, settlementCycle, statusFilter, keyword],
  );

  const allSelected = items.length > 0 && items.every(item => selectedIds.includes(item.id));
  const toggleAll = () => {
    if (allSelected) {
      setSelectedIds(prev => prev.filter(id => !items.some(item => item.id === id)));
    } else {
      setSelectedIds(prev => [...new Set([...prev, ...items.map(item => item.id)])]);
    }
  };
  const toggleOne = (id: number) => {
    setSelectedIds(prev => (prev.includes(id) ? prev.filter(item => item !== id) : [...prev, id]));
  };

  const filteredRiders = useMemo(() => {
    const list = detailData?.riders || [];
    const q = riderSearch.trim().toLowerCase();
    if (!q) return list;
    return list.filter(
      r =>
        String(r.realName || '').toLowerCase().includes(q) ||
        String(r.riderId || '').toLowerCase().includes(q) ||
        String(r.pointName || '').toLowerCase().includes(q) ||
        String(r.idCard || '').toLowerCase().includes(q),
    );
  }, [detailData?.riders, riderSearch]);

  const totalPages = Math.max(1, Math.ceil(total / pageSize));
  const hasFilters = Boolean(month || cityFilter || settlementCycle || keyword.trim() || statusFilter);

  return (
    <section className="pa-page" aria-label="超期提审">
      <div className="wbx-card pa-shell">
        <header className="pa-header">
          <div className="pa-header__lead">
            <span className="pa-header__icon" aria-hidden="true">
              <CalendarClock size={17} />
            </span>
            <div className="pa-header__titles">
              <div className="pa-header__title-row">
                <h2>超期提审</h2>
                <span className="pa-badge pa-badge--source">蓝橙实时直连</span>
                <span className="pa-meta-pill is-primary tabular-nums">
                  共 <strong>{total.toLocaleString()}</strong> 单
                </span>
                {selectedIds.length > 0 && (
                  <span className="pa-meta-pill tabular-nums">
                    已勾选 <strong>{selectedIds.length}</strong> 单
                  </span>
                )}
                {month && (
                  <span className="pa-badge pa-badge--range tabular-nums">
                    <CalendarRange size={11.5} aria-hidden="true" />
                    <span>{month}</span>
                  </span>
                )}
              </div>
              <p>在线查看蓝橙超期提审骑手横向日价，一键转为纵向明细表用于公式匹配</p>
            </div>
          </div>

          <div className="pa-header__actions">
            <button
              type="button"
              className="wbx-btn wbx-btn--sm"
              disabled={loading}
              onClick={() => void loadList(page)}
            >
              <RefreshCw size={13} className={loading ? 'animate-spin' : ''} />
              <span>刷新</span>
            </button>
            <button
              type="button"
              className="wbx-btn wbx-btn--sm wbx-btn--primary"
              disabled={(selectedIds.length === 0 && total === 0) || exporting || loading}
              onClick={() => void exportVertical(selectedIds)}
            >
              {exporting ? <Loader2 size={13} className="animate-spin" /> : <Download size={13} />}
              <span>
                {exporting
                  ? '正在导出…'
                  : selectedIds.length
                    ? `导出已选（${selectedIds.length}）`
                    : '按筛选导出纵表'}
              </span>
            </button>
          </div>
        </header>

        <form
          className="pa-toolbar"
          onSubmit={e => {
            e.preventDefault();
            setPage(1);
            void loadList(1);
          }}
        >
          <div className="pa-toolbar__group">
            <WorkbenchDatePicker
              mode="month"
              compact
              allowClear
              prefixLabel="月份"
              placeholder="全部月份"
              ariaLabel="按月份筛选超期提审"
              value={month}
              onChange={next => {
                setMonth(next);
                setPage(1);
              }}
            />

            <select
              value={cityFilter}
              aria-label="按城市筛选"
              onChange={e => {
                setCityFilter(e.target.value);
                setSelectedIds([]);
                setPage(1);
              }}
              className="pa-select"
            >
              <option value="">全部城市</option>
              {cities.map(c => (
                <option key={c.id} value={c.name}>
                  {c.name}
                </option>
              ))}
            </select>

            <select
              value={settlementCycle}
              aria-label="按结算周期筛选"
              onChange={e => {
                setSettlementCycle(e.target.value);
                setSelectedIds([]);
                setPage(1);
              }}
              className="pa-select pa-select--sm"
            >
              <option value="">全部周期</option>
              {settlementCycles.map(cycle => (
                <option key={cycle} value={cycle}>
                  {cycle}
                </option>
              ))}
            </select>

            <select
              value={statusFilter}
              aria-label="按审批状态筛选"
              onChange={e => {
                setStatusFilter(e.target.value);
                setSelectedIds([]);
                setPage(1);
              }}
              className="pa-select"
            >
              <option value="">全部审批状态</option>
              <option value="2">审批通过</option>
              <option value="1">审批中</option>
              <option value="3">已驳回</option>
            </select>
          </div>

          <div className="pa-toolbar__search">
            <div className="pa-search-box">
              <Search size={13.5} className="pa-search-box__icon" aria-hidden="true" />
              <input
                type="text"
                value={keyword}
                placeholder="搜索审批编号、城市、发起人…"
                onChange={e => setKeyword(e.target.value)}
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
                    void loadList(1, { keyword: '' });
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
              <button
                type="button"
                className="wbx-btn wbx-btn--sm"
                disabled={loading}
                onClick={() => {
                  setMonth('');
                  setCityFilter('');
                  setSettlementCycle('');
                  setKeyword('');
                  setStatusFilter('');
                  setSelectedIds([]);
                  setPage(1);
                  lastQueryKeyRef.current = '1||||';
                  void loadList(1, {
                    month: '',
                    city: '',
                    settlementCycle: '',
                    status: '',
                    keyword: '',
                  });
                }}
              >
                <RotateCcw size={12.5} />
                <span>重置</span>
              </button>
            )}
          </div>
        </form>

        {notice && (
          <div className={`pa-alert ${notice.type === 'success' ? 'is-success' : 'is-error'}`} role="status">
            <span className="pa-alert__text">
              {notice.type === 'success' ? <Check size={14} /> : <AlertCircle size={14} />}
              <span>{notice.text}</span>
            </span>
            <button type="button" onClick={() => setNotice(null)} aria-label="关闭提示">
              <X size={13} />
            </button>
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

        <div className="pa-table-wrap">
          {loading && !items.length ? (
            <div className="p-3">
              <SkeletonRows rows={6} columns={9} label="正在读取蓝橙超期提审数据" />
            </div>
          ) : (
            <table className="pa-table">
              <thead>
                <tr>
                  <th className="w-10 text-center">
                    <input
                      type="checkbox"
                      aria-label="全选超期提审记录"
                      checked={allSelected}
                      disabled={!items.length}
                      onChange={toggleAll}
                    />
                  </th>
                  <th>审批编号</th>
                  <th>月份</th>
                  <th>城市 / 项目</th>
                  <th>周期</th>
                  <th>提审时段</th>
                  <th className="is-num">骑手数</th>
                  <th>审批状态</th>
                  <th>发起人 / 提交时间</th>
                  <th className="is-num">操作</th>
                </tr>
              </thead>
              <tbody>
                {!items.length ? (
                  <tr>
                    <td colSpan={10} className="pa-empty-cell">
                      <div className="pa-empty">
                        <CalendarClock size={24} />
                        <strong>暂无符合条件的超期提审记录</strong>
                        <p>可切换筛选月份、审批状态或清空搜索关键字后重新查询。</p>
                      </div>
                    </td>
                  </tr>
                ) : (
                  items.map(item => {
                    const checked = selectedIds.includes(item.id);
                    const rowExporting = exportingId === item.id;
                    return (
                      <tr
                        key={item.id}
                        className="cursor-pointer"
                        onClick={() => void openDetail(item)}
                      >
                        <td className="text-center" onClick={e => e.stopPropagation()}>
                          <input
                            type="checkbox"
                            checked={checked}
                            aria-label={`选择 ${item.approvalNo || item.id}`}
                            onChange={() => toggleOne(item.id)}
                          />
                        </td>
                        <td className="font-mono font-semibold text-[var(--wbx-text)] whitespace-nowrap">
                          {item.approvalNo || `#${item.id}`}
                        </td>
                        <td className="tabular-nums pa-cell-date">{item.priceMonth || '—'}</td>
                        <td>
                          <div className="pa-cell-city">{item.cityName || '—'}</div>
                          <div className="pa-cell-sub">{item.projectName || '—'}</div>
                        </td>
                        <td>
                          <span className="pa-cycle-tag">{item.settlementCycle || '—'}</span>
                        </td>
                        <td className="tabular-nums whitespace-nowrap text-[var(--wbx-text-secondary)]">
                          {item.segmentLabel || `${item.segmentStart || ''} ~ ${item.segmentEnd || ''}`}
                        </td>
                        <td className="is-num tabular-nums">
                          <span className="pa-price-pill">
                            {item.riderCount ?? 0}
                            <small>人</small>
                          </span>
                        </td>
                        <td className="whitespace-nowrap">
                          <span className={statusPillClass(item.flowStatus, item.flowStatusName)}>
                            {item.flowStatusName || '处理中'}
                          </span>
                        </td>
                        <td>
                          <div className="pa-cell-city">{item.originatorName || '—'}</div>
                          <div className="pa-cell-sub tabular-nums">
                            {formatIsoShort(item.submitTime || item.createdAt)}
                          </div>
                        </td>
                        <td className="is-num whitespace-nowrap" onClick={e => e.stopPropagation()}>
                          <div className="inline-flex items-center justify-end gap-1.5">
                            <button
                              type="button"
                              className="pq-op-mini-btn"
                              onClick={() => void openDetail(item)}
                            >
                              <Eye size={12} />
                              <span>查看日价</span>
                            </button>
                            <button
                              type="button"
                              className="wbx-btn wbx-btn--sm"
                              disabled={rowExporting}
                              onClick={() => void exportVertical([item.id], item.id)}
                            >
                              {rowExporting ? (
                                <Loader2 size={12} className="animate-spin" />
                              ) : (
                                <Download size={12} />
                              )}
                              <span>导出纵表</span>
                            </button>
                          </div>
                        </td>
                      </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          )}
        </div>

        <footer className="pa-footer">
          <div className="pa-footer__meta tabular-nums">
            <span>
              共 <strong>{total.toLocaleString()}</strong> 条记录
            </span>
          </div>
          <div className="pa-footer__nav">
            <button
              type="button"
              className="wbx-btn wbx-btn--sm"
              disabled={page <= 1 || loading}
              onClick={() => setPage(p => Math.max(1, p - 1))}
            >
              上一页
            </button>
            <span className="pa-footer__page tabular-nums">
              第 {page} / {totalPages} 页
            </span>
            <button
              type="button"
              className="wbx-btn wbx-btn--sm"
              disabled={page >= totalPages || loading}
              onClick={() => setPage(p => Math.min(totalPages, p + 1))}
            >
              下一页
            </button>
          </div>
        </footer>
      </div>

      {detailOpen && detailData && (
        <WorkbenchDrawer
          title={`超期提审详情 · ${detailData.overdue.cityName || ''} ${detailData.overdue.priceMonth || ''}`}
          subtitle={`${detailData.overdue.approvalNo || ''} · ${detailData.overdue.settlementCycle || ''} · ${detailData.overdue.segmentLabel || ''}`}
          onClose={() => setDetailOpen(false)}
        >
          <div className="space-y-3 p-1">
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)] p-3 text-xs">
              <div className="flex flex-wrap items-center gap-3">
                <span className="inline-flex items-center gap-1 font-medium text-[var(--wbx-text)]">
                  <UsersRound size={13.5} />
                  <span>骑手 {detailData.riders.length} 人</span>
                </span>
                <span className="text-[var(--wbx-text-muted)]">
                  覆盖日期 {detailData.dates.length} 天
                </span>
                <span className={statusPillClass(detailData.overdue.flowStatus, detailData.overdue.flowStatusName)}>
                  {detailData.overdue.flowStatusName || '处理中'}
                </span>
              </div>
              <button
                type="button"
                className="wbx-btn wbx-btn--sm wbx-btn--primary"
                disabled={exportingId === detailData.overdue.id || detailLoading}
                onClick={() => void exportVertical([detailData.overdue.id], detailData.overdue.id)}
              >
                {exportingId === detailData.overdue.id ? (
                  <Loader2 size={12.5} className="animate-spin" />
                ) : (
                  <Download size={12.5} />
                )}
                <span>转为纵向表并导出</span>
              </button>
            </div>

            <div className="relative">
              <Search
                size={13.5}
                className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-[var(--wbx-text-subtle)]"
              />
              <input
                type="text"
                value={riderSearch}
                onChange={e => setRiderSearch(e.target.value)}
                placeholder="筛选骑手姓名、骑手ID、站点或身份证号…"
                className="w-full h-8 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)] pl-8 pr-3 text-xs text-[var(--wbx-text)] outline-none focus:border-[var(--wbx-primary)]"
              />
            </div>

            {detailLoading ? (
              <div className="py-12 text-center text-xs text-[var(--wbx-text-muted)]">
                <span className="inline-flex items-center gap-2">
                  <Loader2 size={14} className="animate-spin" />
                  正在加载骑手每日单价明细…
                </span>
              </div>
            ) : detailError ? (
              <div className="rounded-lg border border-[var(--wbx-danger-border)] bg-[var(--wbx-danger-soft)] p-3 text-xs text-[var(--wbx-danger)]">
                {detailError}
              </div>
            ) : (
              <div className="overflow-x-auto rounded-xl border border-[var(--wbx-border)]">
                <table className="wbx-table w-full text-xs">
                  <thead>
                    <tr>
                      <th className="sticky left-0 z-10 bg-[var(--wbx-surface-subtle)] min-w-[140px]">站点名称</th>
                      <th className="min-w-[78px]">骑手姓名</th>
                      <th className="min-w-[96px]">骑手ID</th>
                      <th className="min-w-[68px] text-right">上期单价</th>
                      {detailData.dates.map(dateStr => (
                        <th key={dateStr} className="min-w-[58px] text-center tabular-nums">
                          {dateStr.slice(5)}
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {filteredRiders.length === 0 ? (
                      <tr>
                        <td colSpan={4 + detailData.dates.length} className="py-8 text-center text-[var(--wbx-text-muted)]">
                          暂无匹配骑手
                        </td>
                      </tr>
                    ) : (
                      filteredRiders.map((rider, idx) => (
                        <tr key={`${rider.riderId || rider.archiveId || idx}`}>
                          <td className="sticky left-0 z-10 bg-[var(--wbx-surface)] font-medium">
                            {rider.pointName || '—'}
                          </td>
                          <td>{rider.realName || '—'}</td>
                          <td className="font-mono text-[var(--wbx-text-muted)]">{rider.riderId || '—'}</td>
                          <td className="text-right tabular-nums text-[var(--wbx-text-muted)]">
                            {rider.prevPrice != null && rider.prevPrice !== '' ? rider.prevPrice : '—'}
                          </td>
                          {detailData.dates.map(dateStr => {
                            const price = rider.dayPrices?.[dateStr];
                            const hasVal = price !== null && price !== undefined && String(price).trim() !== '';
                            return (
                              <td
                                key={dateStr}
                                className={`text-center tabular-nums ${
                                  hasVal ? 'font-semibold text-[var(--wbx-primary)]' : 'text-[var(--wbx-text-subtle)]'
                                }`}
                              >
                                {hasVal ? price : '—'}
                              </td>
                            );
                          })}
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        </WorkbenchDrawer>
      )}
    </section>
  );
}
