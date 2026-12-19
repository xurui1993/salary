import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertCircle,
  Check,
  CheckCircle2,
  ClipboardList,
  Download,
  Eye,
  FileSpreadsheet,
  KeyRound,
  Loader2,
  RefreshCw,
  RotateCcw,
  Search,
  Upload,
  XCircle,
} from 'lucide-react';
import { WorkbenchDrawer } from './WorkbenchDrawer';
import { SkeletonRows } from './SkeletonRows';
import { saveDownloadBlob } from '../lib/outputDownload';

interface ProjectOption {
  code: string;
  name: string;
}

interface CityOption {
  id: string;
  name: string;
  projects?: string[];
}

interface StatusOption {
  value: number;
  label: string;
}

interface WeekSegment {
  start: string;
  end: string;
}

interface PriceTaskGroupItem {
  id: string;
  priceMonth: string;
  projectCode: string;
  projectName: string;
  cityId: string;
  cityName: string;
  settlementCycles?: string;
  status?: number;
  statusName?: string;
  createdAt?: string;
  detailCount?: number;
}

interface PriceTaskDetailItem {
  id?: number | string;
  pointCode?: string;
  pointName?: string;
  settlementCycle?: string;
  priceCap?: number | string;
  status?: number;
  statusName?: string;
  dailyDates?: string[];
  createdAt?: string;
}

interface PreviewGroupRow {
  row_no: number;
  point_codes: string[];
  point_name: string;
  cycles: string[];
  price_cap: string;
  daily_dates: string[];
}

interface PreviewGroup {
  key: string;
  project_code: string;
  project_name: string;
  city_id: string;
  city_name: string;
  exists_in_platform: boolean;
  existing_info?: {
    id?: string;
    status?: number;
    statusName?: string;
    settlementCycles?: string;
    detailCount?: number;
    createdAt?: string;
  } | null;
  has_weekly: boolean;
  station_count: number;
  rows: PreviewGroupRow[];
}

interface PreviewRow {
  row_no: number;
  project_name: string;
  project_code: string;
  city_name: string;
  city_id: string;
  point_name: string;
  point_code: string;
  cycles: string[];
  price_cap: string;
  daily_dates: string[];
  status: 'valid' | 'error';
  errors: string[];
}

interface PreviewResponse {
  month: string;
  week_segments: WeekSegment[];
  summary: {
    total_rows: number;
    blank_skipped_rows: number;
    effective_rows: number;
    valid_rows: number;
    error_rows: number;
    group_count: number;
    existing_group_count: number;
  };
  groups: PreviewGroup[];
  rows: PreviewRow[];
}

interface BatchCreateResultItem {
  project_code: string;
  project_name: string;
  city_id: string;
  city_name: string;
  station_count: number;
  ok: boolean;
  message: string;
}

interface BatchCreateResponse {
  month: string;
  total_groups: number;
  success_count: number;
  failed_count: number;
  results: BatchCreateResultItem[];
}

interface PriceTaskPanelProps {
  apiFetch: (url: string, options?: RequestInit) => Promise<Response>;
  active?: boolean;
}

function getCurrentMonth(): string {
  const now = new Date();
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}`;
}

function daysInMonth(month: string): number {
  const m = /^(\d{4})-(\d{2})$/.exec(month);
  if (!m) return 30;
  return new Date(Date.UTC(Number(m[1]), Number(m[2]), 0)).getUTCDate();
}

function buildWeekSegmentsFromEnds(month: string, endDays: [number, number, number]): WeekSegment[] {
  const total = daysInMonth(month);
  const pad = (d: number) => String(d).padStart(2, '0');
  const e1 = Math.max(1, Math.min(total - 3, endDays[0]));
  const e2 = Math.max(e1 + 1, Math.min(total - 2, endDays[1]));
  const e3 = Math.max(e2 + 1, Math.min(total - 1, endDays[2]));
  const bounds: [number, number][] = [
    [1, e1],
    [e1 + 1, e2],
    [e2 + 1, e3],
    [e3 + 1, total],
  ];
  return bounds.map(([s, e]) => ({
    start: `${month}-${pad(s)}`,
    end: `${month}-${pad(e)}`,
  }));
}

function defaultWeekSegmentsForMonth(month: string): WeekSegment[] {
  return buildWeekSegmentsFromEnds(month, [7, 15, 22]);
}

function formatDateTime(value?: string): string {
  if (!value) return '—';
  return value.replace('T', ' ').slice(0, 19);
}

function statusBadgeStyle(status?: number): React.CSSProperties {
  if (status === 2) {
    return { background: '#ecfdf5', color: '#047857', border: '1px solid #a7f3d0' };
  }
  if (status === 1) {
    return { background: '#fffbeb', color: '#b45309', border: '1px solid #fde68a' };
  }
  return { background: '#f1f5f9', color: '#475569', border: '1px solid #cbd5e1' };
}

export function PriceTaskPanel({ apiFetch, active = true }: PriceTaskPanelProps) {
  const [subTab, setSubTab] = useState<'import' | 'list'>('import');

  // 系统目录选项
  const [projects, setProjects] = useState<ProjectOption[]>([]);
  const [cities, setCities] = useState<CityOption[]>([]);
  const [cycleOptions, setCycleOptions] = useState<string[]>(['周结', '半月结', '月结', '日结']);
  const [statusOptions, setStatusOptions] = useState<StatusOption[]>([
    { value: 0, label: '未确认' },
    { value: 1, label: '部分确认' },
    { value: 2, label: '已确认' },
  ]);
  const [optionsLoaded, setOptionsLoaded] = useState(false);
  const [authError, setAuthError] = useState<string | null>(null);

  // 批量导入配置
  const [importMonth, setImportMonth] = useState<string>(getCurrentMonth);
  const [weekSegments, setWeekSegments] = useState<WeekSegment[]>(() =>
    defaultWeekSegmentsForMonth(getCurrentMonth()),
  );
  const [tplProjectCode, setTplProjectCode] = useState<string>('');
  const [tplDefaultCycle, setTplDefaultCycle] = useState<string>('');
  const [downloadingTpl, setDownloadingTpl] = useState(false);

  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const [selectedFileName, setSelectedFileName] = useState<string>('');
  const [previewing, setPreviewing] = useState(false);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [previewData, setPreviewData] = useState<PreviewResponse | null>(null);
  const [selectedGroupKeys, setSelectedGroupKeys] = useState<string[]>([]);
  const [creating, setCreating] = useState(false);
  const [createResult, setCreateResult] = useState<BatchCreateResponse | null>(null);

  // 列表查询
  const [queryMonth, setQueryMonth] = useState<string>('');
  const [queryProject, setQueryProject] = useState<string>('');
  const [queryCity, setQueryCity] = useState<string>('');
  const [queryCycle, setQueryCycle] = useState<string>('');
  const [queryStatus, setQueryStatus] = useState<string>('');
  const [pageNum, setPageNum] = useState(1);
  const [pageSize] = useState(20);
  const [listLoading, setListLoading] = useState(false);
  const [listError, setListError] = useState<string | null>(null);
  const [taskList, setTaskList] = useState<PriceTaskGroupItem[]>([]);
  const [taskTotal, setTaskTotal] = useState(0);

  // 明细抽屉
  const [detailGroup, setDetailGroup] = useState<PriceTaskGroupItem | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [detailItems, setDetailItems] = useState<PriceTaskDetailItem[]>([]);

  const loadOptions = useCallback(async () => {
    try {
      const resp = await apiFetch('/api/parttime/price-task/options');
      if (resp.status === 401) {
        const body = await resp.json().catch(() => ({}));
        setAuthError(body?.detail || '新蓝橙登录已失效，请先在「授权管理」重新登录');
        return;
      }
      if (!resp.ok) {
        const body = await resp.json().catch(() => ({}));
        setAuthError(body?.detail || `目录加载失败（HTTP ${resp.status}）`);
        return;
      }
      const data = await resp.json();
      setProjects(Array.isArray(data.projects) ? data.projects : []);
      setCities(Array.isArray(data.cities) ? data.cities : []);
      if (Array.isArray(data.settlement_cycles) && data.settlement_cycles.length > 0) {
        setCycleOptions(data.settlement_cycles);
      }
      if (Array.isArray(data.statuses) && data.statuses.length > 0) {
        setStatusOptions(data.statuses);
      }
      setAuthError(null);
      setOptionsLoaded(true);
    } catch (err) {
      setAuthError(err instanceof Error ? err.message : '无法加载新蓝橙目录');
    }
  }, [apiFetch]);

  const loadTaskList = useCallback(
    async (targetPage = 1) => {
      setListLoading(true);
      setListError(null);
      try {
        const params = new URLSearchParams();
        params.set('page_num', String(targetPage));
        params.set('page_size', String(pageSize));
        if (queryMonth) params.set('month', queryMonth);
        if (queryProject) params.set('project_code', queryProject);
        if (queryCity) params.set('city_id', queryCity);
        if (queryCycle) params.set('cycles', queryCycle);
        if (queryStatus !== '') params.set('status', queryStatus);

        const resp = await apiFetch(`/api/parttime/price-task/list?${params.toString()}`);
        if (resp.status === 401) {
          const body = await resp.json().catch(() => ({}));
          setAuthError(body?.detail || '新蓝橙登录已失效，请先重新登录');
          return;
        }
        if (!resp.ok) {
          const body = await resp.json().catch(() => ({}));
          throw new Error(body?.detail || `查询失败（HTTP ${resp.status}）`);
        }
        const data = await resp.json();
        setTaskList(Array.isArray(data.list) ? data.list : []);
        setTaskTotal(Number(data.total || 0));
        setPageNum(targetPage);
        setAuthError(null);
      } catch (err) {
        setListError(err instanceof Error ? err.message : '价格任务查询失败');
      } finally {
        setListLoading(false);
      }
    },
    [apiFetch, pageSize, queryMonth, queryProject, queryCity, queryCycle, queryStatus],
  );

  useEffect(() => {
    if (!active) return;
    if (!optionsLoaded) {
      void loadOptions();
    }
  }, [active, optionsLoaded, loadOptions]);

  useEffect(() => {
    if (!active || subTab !== 'list') return;
    void loadTaskList(1);
  }, [active, subTab, loadTaskList]);

  const handleMonthChange = (nextMonth: string) => {
    setImportMonth(nextMonth);
    if (/^\d{4}-\d{2}$/.test(nextMonth)) {
      setWeekSegments(defaultWeekSegmentsForMonth(nextMonth));
    }
    setPreviewData(null);
    setCreateResult(null);
  };

  const handleSegmentEndDayChange = (segIndex: number, rawDay: number) => {
    if (segIndex < 0 || segIndex > 2) return;
    const currentEnds: [number, number, number] = [
      Number(weekSegments[0]?.end.slice(8) || 7),
      Number(weekSegments[1]?.end.slice(8) || 15),
      Number(weekSegments[2]?.end.slice(8) || 22),
    ];
    currentEnds[segIndex] = rawDay;
    setWeekSegments(buildWeekSegmentsFromEnds(importMonth, currentEnds));
  };

  const handleDownloadTemplate = async () => {
    setDownloadingTpl(true);
    setPreviewError(null);
    try {
      const resp = await apiFetch('/api/parttime/price-task/template', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          project_codes: tplProjectCode ? [tplProjectCode] : [],
          city_ids: [],
          default_cycle: tplDefaultCycle,
        }),
      });
      if (resp.status === 401) {
        const body = await resp.json().catch(() => ({}));
        setAuthError(body?.detail || '新蓝橙登录已失效，请先重新登录');
        return;
      }
      if (!resp.ok) {
        const body = await resp.json().catch(() => ({}));
        throw new Error(body?.detail || `模板生成失败（HTTP ${resp.status}）`);
      }
      const blob = await resp.blob();
      const cd = resp.headers.get('Content-Disposition') || '';
      const match = /filename\*=UTF-8''([^;]+)/i.exec(cd);
      const filename = match ? decodeURIComponent(match[1]) : '新蓝橙任务价格导入模板.xlsx';
      await saveDownloadBlob(blob, filename);
    } catch (err) {
      setPreviewError(err instanceof Error ? err.message : '模板下载失败');
    } finally {
      setDownloadingTpl(false);
    }
  };

  const handleUploadPreview = async (file: File) => {
    setSelectedFileName(file.name);
    setPreviewing(true);
    setPreviewError(null);
    setCreateResult(null);
    try {
      const form = new FormData();
      form.append('file', file);
      form.append('month', importMonth);
      form.append('week_segments', JSON.stringify(weekSegments));

      const resp = await apiFetch('/api/parttime/price-task/preview', {
        method: 'POST',
        body: form,
      });
      if (resp.status === 401) {
        const body = await resp.json().catch(() => ({}));
        setAuthError(body?.detail || '新蓝橙登录已失效，请先重新登录');
        return;
      }
      if (!resp.ok) {
        const body = await resp.json().catch(() => ({}));
        throw new Error(body?.detail || `解析失败（HTTP ${resp.status}）`);
      }
      const data: PreviewResponse = await resp.json();
      setPreviewData(data);
      // 默认勾选平台尚不存在任务的有效城市分组
      setSelectedGroupKeys(
        data.groups.filter(g => !g.exists_in_platform).map(g => g.key),
      );
      setAuthError(null);
    } catch (err) {
      setPreviewData(null);
      setSelectedGroupKeys([]);
      setPreviewError(err instanceof Error ? err.message : 'Excel 解析失败');
    } finally {
      setPreviewing(false);
      if (fileInputRef.current) {
        fileInputRef.current.value = '';
      }
    }
  };

  const toggleGroupSelection = (key: string) => {
    setSelectedGroupKeys(prev =>
      prev.includes(key) ? prev.filter(k => k !== key) : [...prev, key],
    );
  };

  const handleBatchCreate = async () => {
    if (!previewData) return;
    const targetGroups = previewData.groups.filter(g => selectedGroupKeys.includes(g.key));
    if (!targetGroups.length) {
      setPreviewError('请至少勾选一个待创建的城市任务分组');
      return;
    }
    setCreating(true);
    setPreviewError(null);
    try {
      const resp = await apiFetch('/api/parttime/price-task/batch-create', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          month: previewData.month,
          week_segments: weekSegments,
          groups: targetGroups.map(g => ({
            project_code: g.project_code,
            project_name: g.project_name,
            city_id: g.city_id,
            city_name: g.city_name,
            rows: g.rows.map(r => ({
              point_codes: r.point_codes,
              cycles: r.cycles,
              price_cap: r.price_cap,
              daily_dates: r.daily_dates,
            })),
          })),
        }),
      });
      if (resp.status === 401) {
        const body = await resp.json().catch(() => ({}));
        setAuthError(body?.detail || '新蓝橙登录已失效，请先重新登录');
        return;
      }
      if (!resp.ok) {
        const body = await resp.json().catch(() => ({}));
        throw new Error(body?.detail || `批量创建失败（HTTP ${resp.status}）`);
      }
      const data: BatchCreateResponse = await resp.json();
      setCreateResult(data);
    } catch (err) {
      setPreviewError(err instanceof Error ? err.message : '批量创建请求失败');
    } finally {
      setCreating(false);
    }
  };

  const openDetails = async (item: PriceTaskGroupItem) => {
    setDetailGroup(item);
    setDetailLoading(true);
    setDetailError(null);
    setDetailItems([]);
    try {
      const params = new URLSearchParams({
        month: item.priceMonth,
        project_code: item.projectCode,
        city_id: item.cityId,
      });
      const resp = await apiFetch(`/api/parttime/price-task/details?${params.toString()}`);
      if (!resp.ok) {
        const body = await resp.json().catch(() => ({}));
        throw new Error(body?.detail || `明细查询失败（HTTP ${resp.status}）`);
      }
      const data = await resp.json();
      setDetailItems(Array.isArray(data.items) ? data.items : []);
    } catch (err) {
      setDetailError(err instanceof Error ? err.message : '明细加载失败');
    } finally {
      setDetailLoading(false);
    }
  };

  const filteredCitiesForQuery = useMemo(() => {
    if (!queryProject) return cities;
    return cities.filter(c => !c.projects?.length || c.projects.includes(queryProject));
  }, [cities, queryProject]);

  const errorRows = useMemo(
    () => (previewData ? previewData.rows.filter(r => r.status === 'error') : []),
    [previewData],
  );

  const monthTotalDays = useMemo(() => daysInMonth(importMonth), [importMonth]);
  const totalPages = Math.max(1, Math.ceil(taskTotal / pageSize));

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      {/* 顶部标题与模式切换 */}
      <div
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          flexWrap: 'wrap',
          gap: 12,
          padding: '16px 20px',
          background: '#fff',
          borderRadius: 12,
          border: '1px solid #e2e8f0',
        }}
      >
        <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
          <div
            style={{
              width: 36,
              height: 36,
              borderRadius: 10,
              background: '#eff6ff',
              color: '#1d4ed8',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
            }}
          >
            <ClipboardList size={18} />
          </div>
          <div>
            <div style={{ fontSize: 16, fontWeight: 600, color: '#0f172a' }}>任务价格</div>
            <div style={{ fontSize: 12.5, color: '#64748b', marginTop: 2 }}>
              对接新蓝橙价格任务，支持导出系统真实站点模板并通过 Excel 批量匹配创建各城市各站点兼职单价
            </div>
          </div>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
          <button
            type="button"
            onClick={() => setSubTab('import')}
            style={{
              padding: '7px 14px',
              borderRadius: 8,
              border: subTab === 'import' ? '1px solid #1d4ed8' : '1px solid #cbd5e1',
              background: subTab === 'import' ? '#eff6ff' : '#fff',
              color: subTab === 'import' ? '#1d4ed8' : '#334155',
              fontSize: 13,
              fontWeight: 500,
              cursor: 'pointer',
              display: 'inline-flex',
              alignItems: 'center',
              gap: 6,
            }}
          >
            <FileSpreadsheet size={14} />
            Excel 批量创建
          </button>
          <button
            type="button"
            onClick={() => setSubTab('list')}
            style={{
              padding: '7px 14px',
              borderRadius: 8,
              border: subTab === 'list' ? '1px solid #1d4ed8' : '1px solid #cbd5e1',
              background: subTab === 'list' ? '#eff6ff' : '#fff',
              color: subTab === 'list' ? '#1d4ed8' : '#334155',
              fontSize: 13,
              fontWeight: 500,
              cursor: 'pointer',
              display: 'inline-flex',
              alignItems: 'center',
              gap: 6,
            }}
          >
            <Search size={14} />
            平台任务查询
          </button>
        </div>
      </div>

      {/* 认证提示 */}
      {authError && (
        <div
          style={{
            padding: '12px 16px',
            borderRadius: 10,
            background: '#fef2f2',
            border: '1px solid #fecaca',
            color: '#b91c1c',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 12,
            fontSize: 13,
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
            <KeyRound size={16} />
            <span>{authError}</span>
          </div>
          <button
            type="button"
            onClick={() => void loadOptions()}
            style={{
              padding: '4px 10px',
              borderRadius: 6,
              border: '1px solid #fca5a5',
              background: '#fff',
              color: '#b91c1c',
              fontSize: 12,
              cursor: 'pointer',
            }}
          >
            重试连接
          </button>
        </div>
      )}

      {subTab === 'import' ? (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
          {/* 步骤 1：月份与周结周期 + 导出模板 */}
          <div
            style={{
              background: '#fff',
              borderRadius: 12,
              border: '1px solid #e2e8f0',
              padding: '18px 20px',
              display: 'flex',
              flexDirection: 'column',
              gap: 16,
            }}
          >
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 12 }}>
              <div style={{ fontSize: 14.5, fontWeight: 600, color: '#0f172a' }}>
                1. 配置结算月份、周结周期与获取系统站点模板
              </div>
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                <select
                  value={tplProjectCode}
                  onChange={e => setTplProjectCode(e.target.value)}
                  style={{
                    height: 34,
                    padding: '0 10px',
                    borderRadius: 8,
                    border: '1px solid #cbd5e1',
                    fontSize: 13,
                    color: '#1e293b',
                    background: '#fff',
                  }}
                >
                  <option value="">模板范围：全部项目</option>
                  {projects.map(p => (
                    <option key={p.code} value={p.code}>
                      仅 {p.name}
                    </option>
                  ))}
                </select>
                <select
                  value={tplDefaultCycle}
                  onChange={e => setTplDefaultCycle(e.target.value)}
                  style={{
                    height: 34,
                    padding: '0 10px',
                    borderRadius: 8,
                    border: '1px solid #cbd5e1',
                    fontSize: 13,
                    color: '#1e293b',
                    background: '#fff',
                  }}
                >
                  <option value="">默认结算周期：留空</option>
                  {cycleOptions.map(c => (
                    <option key={c} value={c}>
                      预填：{c}
                    </option>
                  ))}
                </select>
                <button
                  type="button"
                  disabled={downloadingTpl}
                  onClick={() => void handleDownloadTemplate()}
                  style={{
                    height: 34,
                    padding: '0 14px',
                    borderRadius: 8,
                    border: '1px solid #1d4ed8',
                    background: '#1d4ed8',
                    color: '#fff',
                    fontSize: 13,
                    fontWeight: 500,
                    cursor: downloadingTpl ? 'not-allowed' : 'pointer',
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: 6,
                    opacity: downloadingTpl ? 0.7 : 1,
                  }}
                >
                  {downloadingTpl ? <Loader2 size={14} className="animate-spin" /> : <Download size={14} />}
                  {downloadingTpl ? '正在生成系统模板...' : '生成并下载系统模板'}
                </button>
              </div>
            </div>

            <div style={{ display: 'grid', gridTemplateColumns: '220px 1fr', gap: 16, alignItems: 'start' }}>
              <div>
                <label style={{ display: 'block', fontSize: 12.5, color: '#475569', marginBottom: 6, fontWeight: 500 }}>
                  结算月份 *
                </label>
                <input
                  type="month"
                  value={importMonth}
                  onChange={e => handleMonthChange(e.target.value)}
                  style={{
                    width: '100%',
                    height: 36,
                    padding: '0 10px',
                    borderRadius: 8,
                    border: '1px solid #cbd5e1',
                    fontSize: 13.5,
                    color: '#0f172a',
                  }}
                />
                <div style={{ fontSize: 11.5, color: '#64748b', marginTop: 6 }}>
                  所有导入站点将按此月份创建任务（状态默认「未确认」）
                </div>
              </div>

              <div
                style={{
                  background: '#f8fafc',
                  border: '1px solid #e2e8f0',
                  borderRadius: 10,
                  padding: '10px 14px',
                }}
              >
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 8 }}>
                  <span style={{ fontSize: 12.5, fontWeight: 600, color: '#334155' }}>
                    周结周期（共 4 段，连续覆盖整月，含「周结」站点时生效）
                  </span>
                  <span style={{ fontSize: 11.5, color: '#64748b' }}>
                    修改前 3 段结束日后后续自动顺延，第 4 段固定至月末
                  </span>
                </div>
                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(4, minmax(0, 1fr))', gap: 10 }}>
                  {weekSegments.map((seg, idx) => {
                    const startDay = Number(seg.start.slice(8));
                    const endDay = Number(seg.end.slice(8));
                    const maxEnd = idx === 0 ? monthTotalDays - 3 : idx === 1 ? monthTotalDays - 2 : monthTotalDays - 1;
                    return (
                      <div
                        key={idx}
                        style={{
                          background: '#fff',
                          border: '1px solid #e2e8f0',
                          borderRadius: 8,
                          padding: '8px 10px',
                          fontSize: 12.5,
                        }}
                      >
                        <div style={{ color: '#64748b', fontSize: 11.5, marginBottom: 4 }}>第 {idx + 1} 周期</div>
                        <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontWeight: 500, color: '#0f172a' }}>
                          <span>{seg.start.slice(5)}</span>
                          <span style={{ color: '#94a3b8' }}>至</span>
                          {idx < 3 ? (
                            <select
                              value={endDay}
                              onChange={e => handleSegmentEndDayChange(idx, Number(e.target.value))}
                              style={{
                                height: 26,
                                padding: '0 6px',
                                borderRadius: 6,
                                border: '1px solid #cbd5e1',
                                fontSize: 12,
                                color: '#0f172a',
                              }}
                            >
                              {Array.from({ length: Math.max(1, maxEnd - startDay + 1) }, (_, i) => startDay + i).map(d => (
                                <option key={d} value={d}>
                                  {importMonth.slice(5)}-{String(d).padStart(2, '0')}
                                </option>
                              ))}
                            </select>
                          ) : (
                            <span>{seg.end.slice(5)}</span>
                          )}
                        </div>
                      </div>
                    );
                  })}
                </div>
              </div>
            </div>
          </div>

          {/* 步骤 2：上传 Excel 解析预检 */}
          <div
            style={{
              background: '#fff',
              borderRadius: 12,
              border: '1px solid #e2e8f0',
              padding: '18px 20px',
              display: 'flex',
              flexDirection: 'column',
              gap: 14,
            }}
          >
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 10 }}>
              <div>
                <div style={{ fontSize: 14.5, fontWeight: 600, color: '#0f172a' }}>
                  2. 上传 Excel 匹配系统目录并校验
                </div>
                <div style={{ fontSize: 12, color: '#64748b', marginTop: 2 }}>
                  按系统真实「项目名称 / 城市名称 / 站点名称」精确匹配，未填单价与周期的模板行自动忽略
                </div>
              </div>
              <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                {selectedFileName && (
                  <span style={{ fontSize: 12.5, color: '#475569' }}>当前文件：{selectedFileName}</span>
                )}
                <input
                  ref={fileInputRef}
                  type="file"
                  accept=".xlsx,.xls"
                  style={{ display: 'none' }}
                  onChange={e => {
                    const f = e.target.files?.[0];
                    if (f) void handleUploadPreview(f);
                  }}
                />
                <button
                  type="button"
                  disabled={previewing}
                  onClick={() => fileInputRef.current?.click()}
                  style={{
                    height: 36,
                    padding: '0 16px',
                    borderRadius: 8,
                    border: '1px solid #0f766e',
                    background: '#0f766e',
                    color: '#fff',
                    fontSize: 13,
                    fontWeight: 500,
                    cursor: previewing ? 'not-allowed' : 'pointer',
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: 6,
                    opacity: previewing ? 0.7 : 1,
                  }}
                >
                  {previewing ? <Loader2 size={14} className="animate-spin" /> : <Upload size={14} />}
                  {previewing ? '正在匹配校验...' : '上传 Excel 并预检'}
                </button>
              </div>
            </div>

            {previewError && (
              <div
                style={{
                  padding: '10px 14px',
                  borderRadius: 8,
                  background: '#fef2f2',
                  border: '1px solid #fecaca',
                  color: '#b91c1c',
                  fontSize: 13,
                  display: 'flex',
                  alignItems: 'center',
                  gap: 8,
                }}
              >
                <AlertCircle size={15} />
                <span>{previewError}</span>
              </div>
            )}

            {previewData && (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
                {/* 统计分母摘要 */}
                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(5, minmax(0, 1fr))', gap: 10 }}>
                  {[
                    { label: 'Excel 总行数', value: previewData.summary.total_rows, color: '#334155' },
                    { label: '跳过空白行', value: previewData.summary.blank_skipped_rows, color: '#64748b' },
                    { label: '有效匹配行', value: previewData.summary.valid_rows, color: '#047857' },
                    { label: '异常未通过行', value: previewData.summary.error_rows, color: previewData.summary.error_rows > 0 ? '#dc2626' : '#64748b' },
                    { label: '待建城市分组', value: `${selectedGroupKeys.length} / ${previewData.summary.group_count}`, color: '#1d4ed8' },
                  ].map(card => (
                    <div
                      key={card.label}
                      style={{
                        padding: '10px 14px',
                        borderRadius: 10,
                        background: '#f8fafc',
                        border: '1px solid #e2e8f0',
                      }}
                    >
                      <div style={{ fontSize: 12, color: '#64748b' }}>{card.label}</div>
                      <div style={{ fontSize: 18, fontWeight: 700, color: card.color, marginTop: 4 }}>{card.value}</div>
                    </div>
                  ))}
                </div>

                {/* 异常行明细 */}
                {errorRows.length > 0 && (
                  <div
                    style={{
                      border: '1px solid #fecaca',
                      borderRadius: 10,
                      overflow: 'hidden',
                      background: '#fff',
                    }}
                  >
                    <div
                      style={{
                        padding: '8px 14px',
                        background: '#fef2f2',
                        color: '#b91c1c',
                        fontSize: 13,
                        fontWeight: 600,
                      }}
                    >
                      异常未通过明细（{errorRows.length} 行，不会参与创建）
                    </div>
                    <div style={{ maxHeight: 220, overflowY: 'auto' }}>
                      <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12.5 }}>
                        <thead>
                          <tr style={{ background: '#f8fafc', borderBottom: '1px solid #e2e8f0', textAlign: 'left' }}>
                            <th style={{ padding: '8px 12px', width: 70 }}>行号</th>
                            <th style={{ padding: '8px 12px' }}>项目</th>
                            <th style={{ padding: '8px 12px' }}>城市</th>
                            <th style={{ padding: '8px 12px' }}>站点</th>
                            <th style={{ padding: '8px 12px' }}>结算周期</th>
                            <th style={{ padding: '8px 12px' }}>单价上限</th>
                            <th style={{ padding: '8px 12px' }}>失败原因</th>
                          </tr>
                        </thead>
                        <tbody>
                          {errorRows.map(row => (
                            <tr key={row.row_no} style={{ borderBottom: '1px solid #f1f5f9' }}>
                              <td style={{ padding: '7px 12px', color: '#64748b' }}>第 {row.row_no} 行</td>
                              <td style={{ padding: '7px 12px' }}>{row.project_name || '—'}</td>
                              <td style={{ padding: '7px 12px' }}>{row.city_name || '—'}</td>
                              <td style={{ padding: '7px 12px' }}>{row.point_name || '—'}</td>
                              <td style={{ padding: '7px 12px' }}>{row.cycles.join('、') || '—'}</td>
                              <td style={{ padding: '7px 12px' }}>{row.price_cap || '—'}</td>
                              <td style={{ padding: '7px 12px', color: '#dc2626' }}>{row.errors.join('；')}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </div>
                )}

                {/* 按项目+城市分组的待创建清单 */}
                {previewData.groups.length > 0 && (
                  <div style={{ border: '1px solid #e2e8f0', borderRadius: 10, overflow: 'hidden' }}>
                    <div
                      style={{
                        padding: '10px 14px',
                        background: '#f8fafc',
                        borderBottom: '1px solid #e2e8f0',
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        gap: 10,
                      }}
                    >
                      <div style={{ fontSize: 13, fontWeight: 600, color: '#0f172a' }}>
                        按「项目 + 城市」分组预览（{previewData.month}，共 {previewData.groups.length} 组）
                      </div>
                      <button
                        type="button"
                        disabled={creating || selectedGroupKeys.length === 0}
                        onClick={() => void handleBatchCreate()}
                        style={{
                          height: 34,
                          padding: '0 16px',
                          borderRadius: 8,
                          border: 'none',
                          background: selectedGroupKeys.length === 0 ? '#94a3b8' : '#1d4ed8',
                          color: '#fff',
                          fontSize: 13,
                          fontWeight: 500,
                          cursor: creating || selectedGroupKeys.length === 0 ? 'not-allowed' : 'pointer',
                          display: 'inline-flex',
                          alignItems: 'center',
                          gap: 6,
                        }}
                      >
                        {creating ? <Loader2 size={14} className="animate-spin" /> : <Check size={14} />}
                        {creating ? '正在批量创建...' : `确认批量创建（已选 ${selectedGroupKeys.length} 个城市）`}
                      </button>
                    </div>

                    <div style={{ maxHeight: 360, overflowY: 'auto' }}>
                      <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 13 }}>
                        <thead>
                          <tr style={{ background: '#f8fafc', borderBottom: '1px solid #e2e8f0', textAlign: 'left' }}>
                            <th style={{ padding: '9px 12px', width: 44 }}>选择</th>
                            <th style={{ padding: '9px 12px' }}>项目名称</th>
                            <th style={{ padding: '9px 12px' }}>城市名称</th>
                            <th style={{ padding: '9px 12px' }}>配置站点数</th>
                            <th style={{ padding: '9px 12px' }}>站点与单价摘要</th>
                            <th style={{ padding: '9px 12px' }}>平台防重检查</th>
                          </tr>
                        </thead>
                        <tbody>
                          {previewData.groups.map(group => {
                            const checked = selectedGroupKeys.includes(group.key);
                            return (
                              <tr key={group.key} style={{ borderBottom: '1px solid #f1f5f9' }}>
                                <td style={{ padding: '9px 12px' }}>
                                  <input
                                    type="checkbox"
                                    checked={checked}
                                    onChange={() => toggleGroupSelection(group.key)}
                                  />
                                </td>
                                <td style={{ padding: '9px 12px', fontWeight: 500 }}>{group.project_name}</td>
                                <td style={{ padding: '9px 12px', fontWeight: 500 }}>{group.city_name}</td>
                                <td style={{ padding: '9px 12px' }}>{group.station_count} 站</td>
                                <td style={{ padding: '9px 12px', fontSize: 12.5, color: '#475569' }}>
                                  {group.rows
                                    .slice(0, 3)
                                    .map(r => `${r.point_name}（${r.cycles.join('/')} ¥${r.price_cap}）`)
                                    .join('；')}
                                  {group.rows.length > 3 ? ` 等共 ${group.rows.length} 条` : ''}
                                </td>
                                <td style={{ padding: '9px 12px' }}>
                                  {group.exists_in_platform ? (
                                    <span
                                      style={{
                                        display: 'inline-block',
                                        padding: '2px 8px',
                                        borderRadius: 999,
                                        fontSize: 12,
                                        background: '#fffbeb',
                                        color: '#b45309',
                                        border: '1px solid #fde68a',
                                      }}
                                    >
                                      本月已存在（{group.existing_info?.statusName || '已建'} · {group.existing_info?.detailCount ?? 0}站）
                                    </span>
                                  ) : (
                                    <span
                                      style={{
                                        display: 'inline-block',
                                        padding: '2px 8px',
                                        borderRadius: 999,
                                        fontSize: 12,
                                        background: '#ecfdf5',
                                        color: '#047857',
                                        border: '1px solid #a7f3d0',
                                      }}
                                    >
                                      可新建
                                    </span>
                                  )}
                                </td>
                              </tr>
                            );
                          })}
                        </tbody>
                      </table>
                    </div>
                  </div>
                )}

                {/* 批量创建结果 */}
                {createResult && (
                  <div
                    style={{
                      border: '1px solid #cbd5e1',
                      borderRadius: 10,
                      padding: '14px 16px',
                      background: '#f8fafc',
                      display: 'flex',
                      flexDirection: 'column',
                      gap: 10,
                    }}
                  >
                    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                      <div style={{ fontSize: 13.5, fontWeight: 600, color: '#0f172a' }}>
                        批量创建执行结果：共 {createResult.total_groups} 个城市，成功 {createResult.success_count} 个，失败 {createResult.failed_count} 个
                      </div>
                      <button
                        type="button"
                        onClick={() => {
                          setQueryMonth(createResult.month);
                          setSubTab('list');
                        }}
                        style={{
                          padding: '5px 12px',
                          borderRadius: 6,
                          border: '1px solid #1d4ed8',
                          background: '#fff',
                          color: '#1d4ed8',
                          fontSize: 12.5,
                          cursor: 'pointer',
                        }}
                      >
                        前往平台任务查询核对
                      </button>
                    </div>
                    <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                      {createResult.results.map(item => (
                        <div
                          key={`${item.project_code}|${item.city_id}`}
                          style={{
                            display: 'flex',
                            alignItems: 'center',
                            justifyContent: 'space-between',
                            padding: '7px 12px',
                            borderRadius: 8,
                            background: '#fff',
                            border: `1px solid ${item.ok ? '#a7f3d0' : '#fecaca'}`,
                            fontSize: 12.5,
                          }}
                        >
                          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                            {item.ok ? (
                              <CheckCircle2 size={15} color="#059669" />
                            ) : (
                              <XCircle size={15} color="#dc2626" />
                            )}
                            <span style={{ fontWeight: 500 }}>
                              {item.project_name} · {item.city_name}（{item.station_count} 站）
                            </span>
                          </div>
                          <span style={{ color: item.ok ? '#047857' : '#dc2626' }}>{item.message}</span>
                        </div>
                      ))}
                    </div>
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      ) : (
        /* 平台任务查询视图 */
        <div
          style={{
            background: '#fff',
            borderRadius: 12,
            border: '1px solid #e2e8f0',
            padding: '16px 20px',
            display: 'flex',
            flexDirection: 'column',
            gap: 14,
          }}
        >
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, alignItems: 'center' }}>
            <input
              type="month"
              value={queryMonth}
              onChange={e => setQueryMonth(e.target.value)}
              placeholder="结算月份"
              style={{ height: 34, padding: '0 10px', borderRadius: 8, border: '1px solid #cbd5e1', fontSize: 13 }}
            />
            <select
              value={queryProject}
              onChange={e => {
                setQueryProject(e.target.value);
                setQueryCity('');
              }}
              style={{ height: 34, padding: '0 10px', borderRadius: 8, border: '1px solid #cbd5e1', fontSize: 13 }}
            >
              <option value="">全部项目</option>
              {projects.map(p => (
                <option key={p.code} value={p.code}>
                  {p.name}
                </option>
              ))}
            </select>
            <select
              value={queryCity}
              onChange={e => setQueryCity(e.target.value)}
              style={{ height: 34, padding: '0 10px', borderRadius: 8, border: '1px solid #cbd5e1', fontSize: 13 }}
            >
              <option value="">全部城市</option>
              {filteredCitiesForQuery.map(c => (
                <option key={c.id} value={c.id}>
                  {c.name}
                </option>
              ))}
            </select>
            <select
              value={queryCycle}
              onChange={e => setQueryCycle(e.target.value)}
              style={{ height: 34, padding: '0 10px', borderRadius: 8, border: '1px solid #cbd5e1', fontSize: 13 }}
            >
              <option value="">全部周期</option>
              {cycleOptions.map(c => (
                <option key={c} value={c}>
                  {c}
                </option>
              ))}
            </select>
            <select
              value={queryStatus}
              onChange={e => setQueryStatus(e.target.value)}
              style={{ height: 34, padding: '0 10px', borderRadius: 8, border: '1px solid #cbd5e1', fontSize: 13 }}
            >
              <option value="">全部状态</option>
              {statusOptions.map(s => (
                <option key={s.value} value={String(s.value)}>
                  {s.label}
                </option>
              ))}
            </select>

            <button
              type="button"
              onClick={() => void loadTaskList(1)}
              style={{
                height: 34,
                padding: '0 14px',
                borderRadius: 8,
                border: 'none',
                background: '#1d4ed8',
                color: '#fff',
                fontSize: 13,
                cursor: 'pointer',
                display: 'inline-flex',
                alignItems: 'center',
                gap: 6,
              }}
            >
              <Search size={14} />
              查询
            </button>
            <button
              type="button"
              onClick={() => {
                setQueryMonth('');
                setQueryProject('');
                setQueryCity('');
                setQueryCycle('');
                setQueryStatus('');
              }}
              style={{
                height: 34,
                padding: '0 12px',
                borderRadius: 8,
                border: '1px solid #cbd5e1',
                background: '#fff',
                color: '#334155',
                fontSize: 13,
                cursor: 'pointer',
                display: 'inline-flex',
                alignItems: 'center',
                gap: 5,
              }}
            >
              <RotateCcw size={13} />
              重置
            </button>
            <button
              type="button"
              onClick={() => void loadTaskList(pageNum)}
              style={{
                height: 34,
                padding: '0 12px',
                borderRadius: 8,
                border: '1px solid #cbd5e1',
                background: '#fff',
                color: '#334155',
                fontSize: 13,
                cursor: 'pointer',
                display: 'inline-flex',
                alignItems: 'center',
                gap: 5,
              }}
            >
              <RefreshCw size={13} />
              刷新
            </button>
          </div>

          {listError && (
            <div style={{ padding: '10px 14px', borderRadius: 8, background: '#fef2f2', color: '#b91c1c', fontSize: 13 }}>
              {listError}
            </div>
          )}

          {listLoading ? (
            <SkeletonRows rows={5} columns={6} />
          ) : (
            <>
              <div style={{ overflowX: 'auto', border: '1px solid #e2e8f0', borderRadius: 10 }}>
                <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 13 }}>
                  <thead>
                    <tr style={{ background: '#f8fafc', borderBottom: '1px solid #e2e8f0', textAlign: 'left' }}>
                      <th style={{ padding: '10px 14px' }}>创建时间</th>
                      <th style={{ padding: '10px 14px' }}>月份</th>
                      <th style={{ padding: '10px 14px' }}>项目名称</th>
                      <th style={{ padding: '10px 14px' }}>城市名称</th>
                      <th style={{ padding: '10px 14px' }}>结算周期</th>
                      <th style={{ padding: '10px 14px' }}>站点数</th>
                      <th style={{ padding: '10px 14px' }}>状态</th>
                      <th style={{ padding: '10px 14px', width: 90 }}>操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    {taskList.length === 0 ? (
                      <tr>
                        <td colSpan={8} style={{ padding: 32, textAlign: 'center', color: '#64748b' }}>
                          暂无符合条件的价格任务
                        </td>
                      </tr>
                    ) : (
                      taskList.map(item => (
                        <tr key={item.id} style={{ borderBottom: '1px solid #f1f5f9' }}>
                          <td style={{ padding: '10px 14px', color: '#475569' }}>{formatDateTime(item.createdAt)}</td>
                          <td style={{ padding: '10px 14px', fontWeight: 500 }}>{item.priceMonth}</td>
                          <td style={{ padding: '10px 14px' }}>{item.projectName}</td>
                          <td style={{ padding: '10px 14px', fontWeight: 500 }}>{item.cityName}</td>
                          <td style={{ padding: '10px 14px' }}>{item.settlementCycles || '—'}</td>
                          <td style={{ padding: '10px 14px' }}>{item.detailCount ?? '—'}</td>
                          <td style={{ padding: '10px 14px' }}>
                            <span
                              style={{
                                display: 'inline-block',
                                padding: '2px 8px',
                                borderRadius: 999,
                                fontSize: 12,
                                ...statusBadgeStyle(item.status),
                              }}
                            >
                              {item.statusName || '未知'}
                            </span>
                          </td>
                          <td style={{ padding: '10px 14px' }}>
                            <button
                              type="button"
                              onClick={() => void openDetails(item)}
                              style={{
                                padding: '4px 10px',
                                borderRadius: 6,
                                border: '1px solid #cbd5e1',
                                background: '#fff',
                                color: '#1d4ed8',
                                fontSize: 12,
                                cursor: 'pointer',
                                display: 'inline-flex',
                                alignItems: 'center',
                                gap: 4,
                              }}
                            >
                              <Eye size={12} />
                              明细
                            </button>
                          </td>
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>

              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', fontSize: 12.5, color: '#64748b' }}>
                <span>共 {taskTotal} 条任务组，当前第 {pageNum} / {totalPages} 页</span>
                <div style={{ display: 'flex', gap: 8 }}>
                  <button
                    type="button"
                    disabled={pageNum <= 1}
                    onClick={() => void loadTaskList(pageNum - 1)}
                    style={{
                      padding: '4px 10px',
                      borderRadius: 6,
                      border: '1px solid #cbd5e1',
                      background: '#fff',
                      cursor: pageNum <= 1 ? 'not-allowed' : 'pointer',
                      opacity: pageNum <= 1 ? 0.5 : 1,
                    }}
                  >
                    上一页
                  </button>
                  <button
                    type="button"
                    disabled={pageNum >= totalPages}
                    onClick={() => void loadTaskList(pageNum + 1)}
                    style={{
                      padding: '4px 10px',
                      borderRadius: 6,
                      border: '1px solid #cbd5e1',
                      background: '#fff',
                      cursor: pageNum >= totalPages ? 'not-allowed' : 'pointer',
                      opacity: pageNum >= totalPages ? 0.5 : 1,
                    }}
                  >
                    下一页
                  </button>
                </div>
              </div>
            </>
          )}
        </div>
      )}

      {/* 城市站点明细抽屉 */}
      {detailGroup && (
        <WorkbenchDrawer
          onClose={() => setDetailGroup(null)}
          title={`任务明细 · ${detailGroup.projectName} · ${detailGroup.cityName}（${detailGroup.priceMonth}）`}
          wide
        >
          {detailLoading ? (
            <SkeletonRows rows={5} columns={4} />
          ) : detailError ? (
            <div style={{ color: '#b91c1c', fontSize: 13 }}>{detailError}</div>
          ) : detailItems.length === 0 ? (
            <div style={{ color: '#64748b', fontSize: 13 }}>暂无站点明细</div>
          ) : (
            <div style={{ border: '1px solid #e2e8f0', borderRadius: 10, overflow: 'hidden' }}>
              <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 13 }}>
                <thead>
                  <tr style={{ background: '#f8fafc', borderBottom: '1px solid #e2e8f0', textAlign: 'left' }}>
                    <th style={{ padding: '9px 12px' }}>站点名称</th>
                    <th style={{ padding: '9px 12px' }}>结算周期</th>
                    <th style={{ padding: '9px 12px' }}>单价上限（元）</th>
                    <th style={{ padding: '9px 12px' }}>状态</th>
                  </tr>
                </thead>
                <tbody>
                  {detailItems.map((row, idx) => (
                    <tr key={String(row.id ?? idx)} style={{ borderBottom: '1px solid #f1f5f9' }}>
                      <td style={{ padding: '9px 12px', fontWeight: 500 }}>{row.pointName || row.pointCode || '—'}</td>
                      <td style={{ padding: '9px 12px' }}>{row.settlementCycle || '—'}</td>
                      <td style={{ padding: '9px 12px' }}>
                        {row.priceCap != null && row.priceCap !== '' ? `¥${Number(row.priceCap).toFixed(2)}` : '—'}
                      </td>
                      <td style={{ padding: '9px 12px' }}>
                        <span
                          style={{
                            display: 'inline-block',
                            padding: '2px 8px',
                            borderRadius: 999,
                            fontSize: 12,
                            ...statusBadgeStyle(row.status),
                          }}
                        >
                          {row.statusName || '—'}
                        </span>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </WorkbenchDrawer>
      )}
    </div>
  );
}
