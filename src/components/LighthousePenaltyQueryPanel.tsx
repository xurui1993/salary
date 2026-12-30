import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertCircle,
  Download,
  FileWarning,
  Loader2,
  RefreshCw,
  RotateCcw,
  Search,
} from 'lucide-react';
import { saveDownloadBlob } from '../lib/outputDownload';

interface PenaltyDetailItem {
  category: string;
  id: string;
  ctime: string;
  firstRuleName: string;
  secondRuleName: string;
  thirdRuleName: string;
  fourthRuleName: string;
  penaltyTimes: number;
  dataSourceName: string;
  cityName: string;
  siteName: string;
  violatorId: string;
  violatorName: string;
  violationDate: string;
  penaltyObject?: string;
  penaltyAmount: number;
  goodsDamageAmount: number;
  deductAmount?: number;
  outOrderId: string;
  judgeOrderType: string;
  judgeOrderId: string;
  remark: string;
}

interface PenaltyQueryResponse {
  month: string;
  start_date: string;
  end_date: string;
  fetched_at: string;
  stats: {
    total_raw: number;
    excluded_partner: number;
    partner_rows?: number;
    valid_rows: number;
    counts: Record<string, number>;
  };
  summary: {
    matched_rows: number;
    penalty_amount_sum: number;
    goods_damage_sum: number;
    category_counts: Record<string, number>;
  };
  options: {
    categories: string[];
    cities: string[];
    sites: string[];
    city_sites: Record<string, string[]>;
    penalty_objects?: string[];
  };
  pagination: {
    page: number;
    page_size: number;
    total: number;
    total_pages: number;
  };
  items: PenaltyDetailItem[];
}

interface LighthousePenaltyQueryPanelProps {
  apiFetch: (url: string, init?: RequestInit) => Promise<Response>;
  active?: boolean;
}

const DEFAULT_CATEGORIES = ['客诉', '督导扣罚', '刷单', '保温包', '违规补时', '虚假点送达', '其他'] as const;

function currentMonthStr(): string {
  const now = new Date();
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}`;
}

function prevMonthStr(): string {
  const now = new Date();
  const prev = new Date(now.getFullYear(), now.getMonth() - 1, 1);
  return `${prev.getFullYear()}-${String(prev.getMonth() + 1).padStart(2, '0')}`;
}

function formatMoney(val: number | null | undefined): string {
  const n = Number(val ?? 0);
  return Number.isFinite(n) ? `¥${n.toFixed(2)}` : '¥0.00';
}

export const LighthousePenaltyQueryPanel: React.FC<LighthousePenaltyQueryPanelProps> = ({
  apiFetch,
  active = false,
}) => {
  const [month, setMonth] = useState<string>(currentMonthStr);
  const [selectedCategories, setSelectedCategories] = useState<string[]>([]);
  const [city, setCity] = useState<string>('');
  const [site, setSite] = useState<string>('');
  const [penaltyObject, setPenaltyObject] = useState<string>('');
  const [violatorId, setViolatorId] = useState<string>('');
  const [violatorName, setViolatorName] = useState<string>('');
  const [orderId, setOrderId] = useState<string>('');
  const [judgeOrderId, setJudgeOrderId] = useState<string>('');
  const [page, setPage] = useState<number>(1);
  const [pageSize, setPageSize] = useState<number>(50);

  const [data, setData] = useState<PenaltyQueryResponse | null>(null);
  const [loading, setLoading] = useState<boolean>(false);
  const [exporting, setExporting] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);
  const [authRequired, setAuthRequired] = useState<boolean>(false);
  const initializedRef = useRef(false);

  const buildQueryString = useCallback(
    (overrides?: { page?: number; pageSize?: number; refresh?: boolean }) => {
      const params = new URLSearchParams();
      params.set('month', month);
      if (selectedCategories.length > 0) params.set('categories', selectedCategories.join(','));
      if (city.trim()) params.set('city', city.trim());
      if (site.trim()) params.set('site', site.trim());
      if (penaltyObject.trim()) params.set('penalty_object', penaltyObject.trim());
      if (violatorId.trim()) params.set('violator_id', violatorId.trim());
      if (violatorName.trim()) params.set('violator_name', violatorName.trim());
      if (orderId.trim()) params.set('order_id', orderId.trim());
      if (judgeOrderId.trim()) params.set('judge_order_id', judgeOrderId.trim());
      params.set('page', String(overrides?.page ?? page));
      params.set('page_size', String(overrides?.pageSize ?? pageSize));
      if (overrides?.refresh) params.set('refresh', 'true');
      return params.toString();
    },
    [month, selectedCategories, city, site, penaltyObject, violatorId, violatorName, orderId, judgeOrderId, page, pageSize],
  );

  const runQuery = useCallback(
    async (overrides?: { page?: number; pageSize?: number; refresh?: boolean }) => {
      setLoading(true);
      setError(null);
      setAuthRequired(false);
      try {
        const qs = buildQueryString(overrides);
        const resp = await apiFetch(`/api/lighthouse/penalty-detail/query?${qs}`);
        if (!resp.ok) {
          let message = `查询失败（HTTP ${resp.status}）`;
          try {
            const body = await resp.json();
            const detail = body?.detail;
            if (typeof detail === 'string') {
              message = detail;
            } else if (detail && typeof detail === 'object') {
              message = detail.message || message;
              if (detail.code === 'XIAOXIANG_AUTH_REQUIRED') {
                setAuthRequired(true);
              }
            }
          } catch {
            // ignore json parse failure
          }
          setError(message);
          return;
        }
        const json: PenaltyQueryResponse = await resp.json();
        setData(json);
        setPage(json.pagination.page);
      } catch (err) {
        setError(err instanceof Error ? err.message : '网络异常，请稍后重试');
      } finally {
        setLoading(false);
      }
    },
    [apiFetch, buildQueryString],
  );

  useEffect(() => {
    if (active && !initializedRef.current) {
      initializedRef.current = true;
      void runQuery({ page: 1 });
    }
  }, [active, runQuery]);

  const siteOptions = useMemo(() => {
    if (!data?.options) return [];
    if (city && data.options.city_sites[city]) {
      return data.options.city_sites[city];
    }
    return data.options.sites || [];
  }, [data, city]);

  const categoryList = data?.options?.categories?.length
    ? data.options.categories
    : [...DEFAULT_CATEGORIES];

  const toggleCategory = (cat: string) => {
    setSelectedCategories(prev =>
      prev.includes(cat) ? prev.filter(item => item !== cat) : [...prev, cat],
    );
  };

  const handleReset = () => {
    setSelectedCategories([]);
    setCity('');
    setSite('');
    setPenaltyObject('');
    setViolatorId('');
    setViolatorName('');
    setOrderId('');
    setJudgeOrderId('');
    setPage(1);
  };

  const handleExport = async () => {
    setExporting(true);
    setError(null);
    try {
      const qs = buildQueryString({ page: 1 });
      const resp = await apiFetch(`/api/lighthouse/penalty-detail/export?${qs}`);
      if (!resp.ok) {
        let message = `导出失败（HTTP ${resp.status}）`;
        try {
          const body = await resp.json();
          message = typeof body?.detail === 'string' ? body.detail : body?.detail?.message || message;
        } catch {
          // ignore
        }
        setError(message);
        return;
      }
      const blob = await resp.blob();
      const monthNum = Number(month.slice(5, 7)) || new Date().getMonth() + 1;
      const now = new Date();
      const mmdd = `${String(now.getMonth() + 1).padStart(2, '0')}${String(now.getDate()).padStart(2, '0')}`;
      saveDownloadBlob(blob, `${monthNum}月扣款明细查询导出${mmdd}.xlsx`);
    } catch (err) {
      setError(err instanceof Error ? err.message : '导出失败，请稍后重试');
    } finally {
      setExporting(false);
    }
  };

  return (
    <div className="space-y-4 p-4 md:p-5">
      {/* 顶部标题与操作 */}
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-slate-200 bg-white px-5 py-4 shadow-xs">
        <div className="flex items-center gap-3">
          <div className="flex h-9 w-9 items-center justify-center rounded-lg bg-violet-50 text-violet-600">
            <FileWarning size={18} />
          </div>
          <div>
            <h2 className="text-base font-semibold text-slate-900">灯塔查询 · 扣款明细</h2>
            <p className="text-xs text-slate-500">
              按月实时拉取小象灯塔全量扣罚明细（与灯塔页面行数一致，5 分钟服务端缓存）
              {data?.fetched_at ? ` · 最近同步：${data.fetched_at}` : ''}
            </p>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            disabled={loading}
            onClick={() => void runQuery({ page: 1, refresh: true })}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
          >
            <RefreshCw size={14} className={loading ? 'animate-spin' : ''} />
            刷新数据
          </button>
          <button
            type="button"
            disabled={exporting || loading || !data || data.summary.matched_rows === 0}
            onClick={() => void handleExport()}
            className="inline-flex items-center gap-1.5 rounded-lg bg-violet-600 px-3.5 py-1.5 text-xs font-medium text-white hover:bg-violet-700 disabled:opacity-50"
          >
            {exporting ? <Loader2 size={14} className="animate-spin" /> : <Download size={14} />}
            导出当前筛选结果
          </button>
        </div>
      </div>

      {/* 自定义筛选条件区 */}
      <form
        className="space-y-3 rounded-xl border border-slate-200 bg-white p-4 shadow-xs"
        onSubmit={e => {
          e.preventDefault();
          void runQuery({ page: 1 });
        }}
      >
        {/* 6 项扣罚分类快捷筛选 */}
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-xs font-medium text-slate-600">扣罚分类：</span>
          <button
            type="button"
            onClick={() => setSelectedCategories([])}
            className={`rounded-full px-3 py-1 text-xs font-medium transition-colors ${
              selectedCategories.length === 0
                ? 'bg-violet-600 text-white'
                : 'bg-slate-100 text-slate-700 hover:bg-slate-200'
            }`}
          >
            全部{data ? ` (${data.stats.valid_rows})` : ''}
          </button>
          {categoryList.map(cat => {
            const activeCat = selectedCategories.includes(cat);
            const monthCount = data?.stats?.counts?.[cat] ?? 0;
            return (
              <button
                key={cat}
                type="button"
                onClick={() => toggleCategory(cat)}
                className={`rounded-full px-3 py-1 text-xs font-medium transition-colors ${
                  activeCat
                    ? 'bg-violet-600 text-white'
                    : 'bg-slate-100 text-slate-700 hover:bg-slate-200'
                }`}
              >
                {cat}
                {data ? ` (${monthCount})` : ''}
              </button>
            );
          })}
        </div>

        {/* 网格筛选输入 */}
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
          <label className="flex flex-col gap-1 text-xs text-slate-600">
            <span className="font-medium">月份</span>
            <div className="flex items-center gap-1.5">
              <input
                type="month"
                value={month}
                onChange={e => {
                  setMonth(e.target.value);
                  setCity('');
                  setSite('');
                  setPage(1);
                }}
                className="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 focus:border-violet-500 focus:outline-none"
              />
              <button
                type="button"
                onClick={() => setMonth(currentMonthStr())}
                className="shrink-0 rounded-md border border-slate-200 px-2 py-1.5 text-[11px] text-slate-600 hover:bg-slate-50"
              >
                本月
              </button>
              <button
                type="button"
                onClick={() => setMonth(prevMonthStr())}
                className="shrink-0 rounded-md border border-slate-200 px-2 py-1.5 text-[11px] text-slate-600 hover:bg-slate-50"
              >
                上月
              </button>
            </div>
          </label>

          <label className="flex flex-col gap-1 text-xs text-slate-600">
            <span className="font-medium">城市</span>
            <select
              value={city}
              onChange={e => {
                setCity(e.target.value);
                setSite('');
              }}
              className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 focus:border-violet-500 focus:outline-none"
            >
              <option value="">全部城市</option>
              {(data?.options?.cities || []).map(c => (
                <option key={c} value={c}>
                  {c}
                </option>
              ))}
            </select>
          </label>

          <label className="flex flex-col gap-1 text-xs text-slate-600">
            <span className="font-medium">站点名称</span>
            <input
              type="text"
              list="lighthouse-penalty-sites"
              value={site}
              onChange={e => setSite(e.target.value)}
              placeholder="选择或输入站点关键词"
              className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 focus:border-violet-500 focus:outline-none"
            />
            <datalist id="lighthouse-penalty-sites">
              {siteOptions.map(s => (
                <option key={s} value={s} />
              ))}
            </datalist>
          </label>

          <label className="flex flex-col gap-1 text-xs text-slate-600">
            <span className="font-medium">扣罚对象</span>
            <select
              value={penaltyObject}
              onChange={e => setPenaltyObject(e.target.value)}
              className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 focus:border-violet-500 focus:outline-none"
            >
              <option value="">全部对象</option>
              {(data?.options?.penalty_objects || ['配送员', '合作商']).map(obj => (
                <option key={obj} value={obj}>
                  {obj}
                </option>
              ))}
            </select>
          </label>

          <label className="flex flex-col gap-1 text-xs text-slate-600">
            <span className="font-medium">违规人 ID</span>
            <input
              type="text"
              value={violatorId}
              onChange={e => setViolatorId(e.target.value)}
              placeholder="输入违规人 ID"
              className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 focus:border-violet-500 focus:outline-none"
            />
          </label>

          <label className="flex flex-col gap-1 text-xs text-slate-600">
            <span className="font-medium">违规人姓名</span>
            <input
              type="text"
              value={violatorName}
              onChange={e => setViolatorName(e.target.value)}
              placeholder="输入违规人姓名"
              className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 focus:border-violet-500 focus:outline-none"
            />
          </label>

          <label className="flex flex-col gap-1 text-xs text-slate-600">
            <span className="font-medium">订单号</span>
            <input
              type="text"
              value={orderId}
              onChange={e => setOrderId(e.target.value)}
              placeholder="输入订单号"
              className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 focus:border-violet-500 focus:outline-none"
            />
          </label>

          <label className="flex flex-col gap-1 text-xs text-slate-600">
            <span className="font-medium">判责单号</span>
            <input
              type="text"
              value={judgeOrderId}
              onChange={e => setJudgeOrderId(e.target.value)}
              placeholder="输入判责单号"
              className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 focus:border-violet-500 focus:outline-none"
            />
          </label>

          <div className="flex items-end gap-2">
            <button
              type="submit"
              disabled={loading}
              className="inline-flex flex-1 items-center justify-center gap-1.5 rounded-lg bg-slate-900 px-3 py-1.5 text-xs font-medium text-white hover:bg-slate-800 disabled:opacity-50"
            >
              {loading ? <Loader2 size={14} className="animate-spin" /> : <Search size={14} />}
              查询
            </button>
            <button
              type="button"
              onClick={handleReset}
              className="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-600 hover:bg-slate-50"
            >
              <RotateCcw size={13} />
              重置
            </button>
          </div>
        </div>
      </form>

      {/* 错误/认证提示 */}
      {error && (
        <div className="flex items-start gap-2 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-700">
          <AlertCircle size={16} className="mt-0.5 shrink-0" />
          <div>
            <div className="font-medium">{error}</div>
            {authRequired && (
              <div className="mt-1 text-rose-600">
                请前往左侧「平台管理 → 授权管理」完成小象灯塔扫码登录后，再点击「刷新数据」。
              </div>
            )}
          </div>
        </div>
      )}

      {/* 统计汇总栏 */}
      {data && (
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
          <div className="rounded-xl border border-slate-200 bg-white px-4 py-3">
            <div className="text-[11px] text-slate-500">命中条数 / 当月全量总数</div>
            <div className="mt-1 text-lg font-semibold text-slate-900">
              {data.summary.matched_rows.toLocaleString()}
              <span className="ml-1 text-xs font-normal text-slate-400">
                / {data.stats.valid_rows.toLocaleString()}
                {typeof data.stats.partner_rows === 'number'
                  ? `（含合作商 ${data.stats.partner_rows}）`
                  : ''}
              </span>
            </div>
          </div>
          <div className="rounded-xl border border-slate-200 bg-white px-4 py-3">
            <div className="text-[11px] text-slate-500">筛选扣罚金额合计</div>
            <div className="mt-1 text-lg font-semibold text-rose-600">
              {formatMoney(data.summary.penalty_amount_sum)}
            </div>
          </div>
          <div className="rounded-xl border border-slate-200 bg-white px-4 py-3">
            <div className="text-[11px] text-slate-500">筛选货损金额合计</div>
            <div className="mt-1 text-lg font-semibold text-amber-600">
              {formatMoney(data.summary.goods_damage_sum)}
            </div>
          </div>
          <div className="rounded-xl border border-slate-200 bg-white px-4 py-3">
            <div className="text-[11px] text-slate-500">查询账期范围</div>
            <div className="mt-1 text-sm font-semibold text-slate-800">
              {data.start_date} 至 {data.end_date}
            </div>
          </div>
        </div>
      )}

      {/* 明细结果表格 */}
      <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-xs">
        <div className="overflow-x-auto">
          <table className="min-w-full border-collapse text-left text-xs">
            <thead className="bg-slate-50 text-slate-700">
              <tr>
                {[
                  '扣罚分类', '违规日期', '城市', '站点名称', '扣罚对象', '违规人ID', '违规人姓名',
                  '扣罚金额', '货损金额', '扣款金额', '一级类目', '二级类目', '三级类目', '四级类目',
                  '判责单类型', '判责单号', '订单号', '违规来源', '违规次数', '扣罚ID', '创建时间', '备注',
                ].map(col => (
                  <th
                    key={col}
                    className="whitespace-nowrap border-b border-slate-200 px-3 py-2.5 font-semibold"
                  >
                    {col}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100 text-slate-700">
              {loading && !data ? (
                <tr>
                  <td colSpan={20} className="px-4 py-10 text-center text-slate-500">
                    <Loader2 size={18} className="mx-auto mb-2 animate-spin text-violet-500" />
                    正在查询小象灯塔扣款明细...
                  </td>
                </tr>
              ) : !data || data.items.length === 0 ? (
                <tr>
                  <td colSpan={20} className="px-4 py-10 text-center text-slate-400">
                    暂无符合条件的扣款明细记录
                  </td>
                </tr>
              ) : (
                data.items.map(item => (
                  <tr key={item.id} className="hover:bg-slate-50/80">
                    <td className="whitespace-nowrap px-3 py-2">
                      <span className="inline-flex rounded-md bg-violet-50 px-2 py-0.5 text-[11px] font-medium text-violet-700">
                        {item.category}
                      </span>
                    </td>
                    <td className="whitespace-nowrap px-3 py-2">{item.violationDate || '—'}</td>
                    <td className="whitespace-nowrap px-3 py-2">{item.cityName || '—'}</td>
                    <td className="whitespace-nowrap px-3 py-2">{item.siteName || '—'}</td>
                    <td className="whitespace-nowrap px-3 py-2">{item.penaltyObject || '—'}</td>
                    <td className="whitespace-nowrap px-3 py-2 font-mono">{item.violatorId || '—'}</td>
                    <td className="whitespace-nowrap px-3 py-2 font-medium text-slate-900">
                      {item.violatorName || '—'}
                    </td>
                    <td className="whitespace-nowrap px-3 py-2 text-right font-mono text-rose-600">
                      {formatMoney(item.penaltyAmount)}
                    </td>
                    <td className="whitespace-nowrap px-3 py-2 text-right font-mono text-amber-600">
                      {formatMoney(item.goodsDamageAmount)}
                    </td>
                    <td className="whitespace-nowrap px-3 py-2 text-right font-mono font-semibold text-rose-700">
                      {formatMoney(item.deductAmount ?? -(item.penaltyAmount + item.goodsDamageAmount))}
                    </td>
                    <td className="whitespace-nowrap px-3 py-2">{item.firstRuleName || '—'}</td>
                    <td className="whitespace-nowrap px-3 py-2">{item.secondRuleName || '—'}</td>
                    <td className="whitespace-nowrap px-3 py-2">{item.thirdRuleName || '—'}</td>
                    <td className="whitespace-nowrap px-3 py-2">{item.fourthRuleName || '—'}</td>
                    <td className="whitespace-nowrap px-3 py-2">{item.judgeOrderType || '—'}</td>
                    <td className="whitespace-nowrap px-3 py-2 font-mono">{item.judgeOrderId || '—'}</td>
                    <td className="whitespace-nowrap px-3 py-2 font-mono">{item.outOrderId || '—'}</td>
                    <td className="whitespace-nowrap px-3 py-2">{item.dataSourceName || '—'}</td>
                    <td className="whitespace-nowrap px-3 py-2 text-center">{item.penaltyTimes}</td>
                    <td className="whitespace-nowrap px-3 py-2 font-mono">{item.id}</td>
                    <td className="whitespace-nowrap px-3 py-2">{item.ctime || '—'}</td>
                    <td className="max-w-xs truncate px-3 py-2" title={item.remark}>
                      {item.remark || '—'}
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>

        {/* 分页条 */}
        {data && data.pagination.total > 0 && (
          <div className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-200 bg-slate-50/60 px-4 py-2.5 text-xs text-slate-600">
            <div>
              共 {data.pagination.total.toLocaleString()} 条 · 第 {data.pagination.page} /{' '}
              {data.pagination.total_pages} 页
            </div>
            <div className="flex items-center gap-2">
              <select
                value={pageSize}
                onChange={e => {
                  const nextSize = Number(e.target.value);
                  setPageSize(nextSize);
                  void runQuery({ page: 1, pageSize: nextSize });
                }}
                className="rounded border border-slate-300 bg-white px-2 py-1 text-xs"
              >
                {[50, 100, 200].map(sz => (
                  <option key={sz} value={sz}>
                    {sz} 条/页
                  </option>
                ))}
              </select>
              <button
                type="button"
                disabled={loading || data.pagination.page <= 1}
                onClick={() => void runQuery({ page: data.pagination.page - 1 })}
                className="rounded border border-slate-300 bg-white px-2.5 py-1 hover:bg-slate-100 disabled:opacity-40"
              >
                上一页
              </button>
              <button
                type="button"
                disabled={loading || data.pagination.page >= data.pagination.total_pages}
                onClick={() => void runQuery({ page: data.pagination.page + 1 })}
                className="rounded border border-slate-300 bg-white px-2.5 py-1 hover:bg-slate-100 disabled:opacity-40"
              >
                下一页
              </button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
};
