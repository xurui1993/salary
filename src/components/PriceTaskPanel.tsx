import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertCircle,
  ArrowLeft,
  CalendarRange,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  ClipboardList,
  Download,
  FileSpreadsheet,
  KeyRound,
  Layers,
  List,
  Loader2,
  Plus,
  RefreshCw,
  RotateCcw,
  Save,
  Search,
  ShieldCheck,
  Upload,
  X,
  XCircle,
} from 'lucide-react';
import { WorkbenchDatePicker } from './WorkbenchDatePicker';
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
  id?: string | number;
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

interface FlatPriceTaskItem {
  id: number | string;
  priceMonth: string;
  projectCode: string;
  projectName: string;
  cityId: string;
  cityName: string;
  groupStatus?: number;
  groupStatusName?: string;
  pointCode: string;
  pointName: string;
  settlementCycle: string;
  priceCap: string;
  status?: number;
  statusName?: string;
  dailyDates: string[];
  dailyDatesText?: string;
  weekSegmentsText?: string;
  createdAt?: string;
  confirmedAt?: string;
}

interface FlatDetailsSummary {
  group_count: number;
  total_items: number;
  confirmed_items: number;
  unconfirmed_items: number;
  unconfirmed_groups: number;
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
  has_weekly: boolean;
  station_count: number;
  rows: PreviewGroupRow[];
}

interface PreviewUpdateItem {
  key: string;
  task_id: string | number;
  row_no: number;
  project_code: string;
  project_name: string;
  city_id: string;
  city_name: string;
  point_code: string;
  point_name: string;
  settlement_cycle: string;
  old_price_cap: string;
  price_cap: string;
  old_daily_dates: string[];
  daily_dates: string[];
  status_name: string;
}

interface PreviewRow {
  row_no: number;
  project_name: string;
  city_name: string;
  point_name: string;
  cycles: string[];
  price_cap: string;
  status: 'valid' | 'error';
  errors: string[];
}

interface PreviewResponse {
  month: string;
  week_segments: WeekSegment[];
  week_segments_text: string;
  week_source: string;
  summary: {
    total_rows: number;
    blank_skipped_rows: number;
    effective_rows: number;
    valid_rows: number;
    error_rows: number;
    create_group_count: number;
    add_station_group_count: number;
    update_item_count: number;
    unchanged_count: number;
  };
  create_groups: PreviewGroup[];
  add_station_groups: PreviewGroup[];
  update_items: PreviewUpdateItem[];
  rows: PreviewRow[];
}

interface ActionResultItem {
  action?: string;
  label: string;
  ok: boolean;
  message: string;
}

interface PendingConfirmGroup {
  month: string;
  project_code: string;
  project_name: string;
  city_id: string;
  city_name: string;
  station_count?: number;
}

interface ApplyImportResponse {
  month: string;
  auto_confirm?: boolean;
  total_actions: number;
  success_count: number;
  failed_count: number;
  confirmed_count?: number;
  pending_confirm_groups?: PendingConfirmGroup[];
  results: ActionResultItem[];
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

function defaultWeekSegmentsForMonth(month: string): WeekSegment[] {
  const total = daysInMonth(month);
  const pad = (d: number) => String(d).padStart(2, '0');
  const bounds: [number, number][] = [
    [1, Math.min(7, total)],
    [8, Math.min(15, total)],
    [16, Math.min(22, total)],
    [23, total],
  ];
  return bounds.map(([s, e]) => ({
    start: `${month}-${pad(s)}`,
    end: `${month}-${pad(e)}`,
  }));
}

function formatWeekSegmentsShort(segments: WeekSegment[]): string {
  return segments
    .map(seg => {
      if (seg.start.length < 10 || seg.end.length < 10) return '';
      return `${Number(seg.start.slice(5, 7))}.${Number(seg.start.slice(8, 10))}-${Number(seg.end.slice(5, 7))}.${Number(seg.end.slice(8, 10))}`;
    })
    .filter(Boolean)
    .join('；');
}

function parseWeekSegmentsClient(text: string, month: string): { segments: WeekSegment[]; error: string | null } {
  const raw = text.trim();
  if (!raw) return { segments: defaultWeekSegmentsForMonth(month), error: null };
  const totalDays = daysInMonth(month);
  const targetYear = Number(month.slice(0, 4));
  const targetMonth = Number(month.slice(5, 7));
  const chunks = raw.split(/[;；,，、\n]+/).map(s => s.trim()).filter(Boolean);
  if (chunks.length < 1 || chunks.length > 6) {
    return { segments: [], error: `周结周期段数（${chunks.length} 段）须在 1 到 6 段之间` };
  }

  const parseDay = (token: string): { day: number | null; err: string | null } => {
    const t = token.trim();
    const mFull = /^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$/.exec(t);
    if (mFull) {
      const y = Number(mFull[1]);
      const mo = Number(mFull[2]);
      const d = Number(mFull[3]);
      if (y !== targetYear || mo !== targetMonth) return { day: null, err: `日期「${t}」不在 ${month} 内` };
      if (d < 1 || d > totalDays) return { day: null, err: `日期「${t}」超出当月天数` };
      return { day: d, err: null };
    }
    const mMd = /^(\d{1,2})\s*[-./月]\s*(\d{1,2})\s*日?$/.exec(t);
    if (mMd) {
      const mo = Number(mMd[1]);
      const d = Number(mMd[2]);
      if (mo !== targetMonth) return { day: null, err: `日期「${t}」与 ${targetMonth} 月不一致` };
      if (d < 1 || d > totalDays) return { day: null, err: `日期「${t}」超出当月天数` };
      return { day: d, err: null };
    }
    if (/^\d{1,2}$/.test(t)) {
      const d = Number(t);
      if (d < 1 || d > totalDays) return { day: null, err: `日号「${t}」超出当月天数` };
      return { day: d, err: null };
    }
    return { day: null, err: `无法识别日期「${t}」` };
  };

  const segments: WeekSegment[] = [];
  let expected = 1;
  const pad = (d: number) => String(d).padStart(2, '0');
  for (const chunk of chunks) {
    const explicitParts = chunk.split(/\s*(?:[~～—–]|至|到)\s*/);
    let left = '';
    let right = '';
    if (explicitParts.length === 2) {
      [left, right] = explicitParts;
    } else {
      const pairMatch =
        /^(\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[./月]\d{1,2}日?|\d{1,2}-\d{1,2}|\d{1,2})\s*-\s*(\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[./月]\d{1,2}日?|\d{1,2}-\d{1,2}|\d{1,2})$/.exec(
          chunk,
        );
      if (!pairMatch) {
        return { segments: [], error: `分段「${chunk}」格式无效，示例：1.1-1.10 或 12-01至12-06` };
      }
      left = pairMatch[1];
      right = pairMatch[2];
    }
    const s = parseDay(left);
    if (s.err || s.day == null) return { segments: [], error: s.err };
    const e = parseDay(right);
    if (e.err || e.day == null) return { segments: [], error: e.err };
    if (s.day !== expected || s.day > e.day) {
      return { segments: [], error: `周期分段不能有间隔或重叠（期望从 ${targetMonth}.${expected} 开始）` };
    }
    segments.push({ start: `${month}-${pad(s.day)}`, end: `${month}-${pad(e.day)}` });
    expected = e.day + 1;
  }
  if (expected - 1 !== totalDays) {
    return { segments: [], error: `周结周期必须覆盖到月末（${targetMonth}.${totalDays}）` };
  }
  return { segments, error: null };
}

function normalizePriceString(raw: string): { valid: boolean; formatted: string } {
  const cleaned = raw.trim().replace(/[￥¥,]/g, '');
  if (!cleaned) return { valid: false, formatted: '' };
  if (!/^\d+(?:\.\d{1,2})?$/.test(cleaned)) return { valid: false, formatted: '' };
  const num = Number(cleaned);
  if (!Number.isFinite(num) || num <= 0) return { valid: false, formatted: '' };
  return { valid: true, formatted: num.toFixed(2) };
}

function statusPillClass(status?: number): string {
  if (status === 2) return 'pt-status-pill is-confirmed';
  if (status === 1) return 'pt-status-pill is-partial';
  return 'pt-status-pill is-pending';
}

function formatDateTime(value?: string): string {
  if (!value) return '—';
  return value.replace('T', ' ').slice(0, 16);
}

export function PriceTaskPanel({ apiFetch, active = true }: PriceTaskPanelProps) {
  // 目录选项
  const [projects, setProjects] = useState<ProjectOption[]>([]);
  const [cities, setCities] = useState<CityOption[]>([]);
  const [cycleOptions, setCycleOptions] = useState<string[]>(['周结', '半月结', '月结', '日结']);
  const [statusOptions, setStatusOptions] = useState<StatusOption[]>([
    { value: 0, label: '未确认' },
    { value: 1, label: '部分确认' },
    { value: 2, label: '已确认' },
  ]);
  const optionsLoadedRef = useRef(false);

  // 主工作台状态
  const [viewMode, setViewMode] = useState<'flat' | 'groups'>('flat');
  const [month, setMonth] = useState<string>(getCurrentMonth);
  const [projectCode, setProjectCode] = useState<string>('');
  const [cityId, setCityId] = useState<string>('');
  const [cycleFilter, setCycleFilter] = useState<string>('');
  const [statusFilter, setStatusFilter] = useState<string>('');
  const [keyword, setKeyword] = useState<string>('');

  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [needsAuth, setNeedsAuth] = useState(false);
  const [notice, setNotice] = useState('');

  const [flatItems, setFlatItems] = useState<FlatPriceTaskItem[]>([]);
  const [groups, setGroups] = useState<PriceTaskGroupItem[]>([]);
  const [weekSummaryText, setWeekSummaryText] = useState('');
  const [summary, setSummary] = useState<FlatDetailsSummary>({
    group_count: 0,
    total_items: 0,
    confirmed_items: 0,
    unconfirmed_items: 0,
    unconfirmed_groups: 0,
  });

  // 跨城市批量改价草稿：taskId -> edited price string
  const [priceDrafts, setPriceDrafts] = useState<Record<string, string>>({});
  const [selectedItemIds, setSelectedItemIds] = useState<string[]>([]);
  const [bulkPriceInput, setBulkPriceInput] = useState<string>('');
  const [savingBatch, setSavingBatch] = useState(false);

  // 城市组勾选与确认弹窗
  const [selectedGroupKeys, setSelectedGroupKeys] = useState<string[]>([]);
  const [confirmModalGroups, setConfirmModalGroups] = useState<PriceTaskGroupItem[] | null>(null);
  const [confirming, setConfirming] = useState(false);

  // 批量导入 / 模板 3 步聚焦向导抽屉
  const [importDrawerOpen, setImportDrawerOpen] = useState(false);
  const [wizardStep, setWizardStep] = useState<1 | 2 | 3>(1);
  const [isDragOver, setIsDragOver] = useState(false);
  const [importMonth, setImportMonth] = useState<string>(getCurrentMonth);
  const [weekText, setWeekText] = useState<string>(() =>
    formatWeekSegmentsShort(defaultWeekSegmentsForMonth(getCurrentMonth())),
  );
  const [weekError, setWeekError] = useState<string | null>(null);
  const [tplProjectCode, setTplProjectCode] = useState<string>('');
  const [tplDefaultCycle, setTplDefaultCycle] = useState<string>('');
  const [downloadingMode, setDownloadingMode] = useState<string>('');

  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const [selectedFileName, setSelectedFileName] = useState('');
  const [previewing, setPreviewing] = useState(false);
  const [previewError, setPreviewError] = useState('');
  const [previewData, setPreviewData] = useState<PreviewResponse | null>(null);
  const [checkedCreateKeys, setCheckedCreateKeys] = useState<string[]>([]);
  const [checkedAddKeys, setCheckedAddKeys] = useState<string[]>([]);
  const [checkedUpdateKeys, setCheckedUpdateKeys] = useState<string[]>([]);
  const [expandedGroupKeys, setExpandedGroupKeys] = useState<string[]>([]);
  const [autoConfirmOnApply, setAutoConfirmOnApply] = useState(false);
  const [applyingImport, setApplyingImport] = useState(false);
  const [applyResults, setApplyResults] = useState<ApplyImportResponse | null>(null);
  const [confirmingInWizard, setConfirmingInWizard] = useState(false);
  const [wizardConfirmedDone, setWizardConfirmedDone] = useState(false);

  const loadedOnceRef = useRef(false);

  const showTempNotice = useCallback((msg: string) => {
    setNotice(msg);
    window.setTimeout(() => {
      setNotice(prev => (prev === msg ? '' : prev));
    }, 5000);
  }, []);

  const loadOptions = useCallback(async () => {
    if (optionsLoadedRef.current) return;
    try {
      const resp = await apiFetch('/api/parttime/price-task/options', { cache: 'no-store' });
      if (resp.status === 401) {
        setNeedsAuth(true);
        const body = await resp.json().catch(() => ({}));
        setError(body?.detail || '新蓝橙登录已失效，请先完成登录');
        return;
      }
      if (!resp.ok) return;
      const data = await resp.json();
      setProjects(Array.isArray(data.projects) ? data.projects : []);
      setCities(Array.isArray(data.cities) ? data.cities : []);
      if (Array.isArray(data.settlement_cycles) && data.settlement_cycles.length > 0) {
        setCycleOptions(data.settlement_cycles);
      }
      if (Array.isArray(data.statuses) && data.statuses.length > 0) {
        setStatusOptions(data.statuses);
      }
      optionsLoadedRef.current = true;
    } catch {
      /* ignore optional dropdown load error */
    }
  }, [apiFetch]);

  const loadWorkbench = useCallback(
    async (overrides?: {
      month?: string;
      projectCode?: string;
      cityId?: string;
      cycleFilter?: string;
      statusFilter?: string;
    }) => {
      setLoading(true);
      setError('');
      setNeedsAuth(false);
      try {
        const m = overrides?.month ?? month;
        const p = overrides?.projectCode ?? projectCode;
        const c = overrides?.cityId ?? cityId;
        const cyc = overrides?.cycleFilter ?? cycleFilter;
        const st = overrides?.statusFilter ?? statusFilter;

        const qs = new URLSearchParams();
        if (m) qs.set('month', m);
        if (p) qs.set('project_code', p);
        if (c) qs.set('city_id', c);
        if (cyc) qs.set('cycles', cyc);
        if (st !== '') qs.set('status', st);

        const resp = await apiFetch(`/api/parttime/price-task/flat-details?${qs.toString()}`, {
          cache: 'no-store',
        });
        if (resp.status === 401) {
          setNeedsAuth(true);
          const body = await resp.json().catch(() => ({}));
          setError(body?.detail || '新蓝橙登录已失效，请先完成登录');
          setFlatItems([]);
          setGroups([]);
          return;
        }
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) {
          throw new Error(typeof data.detail === 'string' ? data.detail : '加载价格任务失败');
        }
        setFlatItems(Array.isArray(data.items) ? data.items : []);
        setGroups(Array.isArray(data.groups) ? data.groups : []);
        setWeekSummaryText(data.week_segments_text || '');
        if (data.summary) {
          setSummary(data.summary);
        }
        setPriceDrafts({});
        setSelectedItemIds([]);
        setSelectedGroupKeys([]);
        loadedOnceRef.current = true;
      } catch (err) {
        setError(err instanceof Error ? err.message : '加载价格任务失败');
      } finally {
        setLoading(false);
      }
    },
    [apiFetch, cityId, cycleFilter, month, projectCode, statusFilter],
  );

  useEffect(() => {
    if (!active) return;
    void loadOptions();
    if (!loadedOnceRef.current) {
      void loadWorkbench();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active]);

  const filteredCities = useMemo(() => {
    if (!projectCode) return cities;
    return cities.filter(c => !c.projects?.length || c.projects.includes(projectCode));
  }, [cities, projectCode]);

  const visibleItems = useMemo(() => {
    const kw = keyword.trim().toLowerCase();
    if (!kw) return flatItems;
    return flatItems.filter(
      it =>
        it.pointName.toLowerCase().includes(kw) ||
        it.cityName.toLowerCase().includes(kw) ||
        it.projectName.toLowerCase().includes(kw) ||
        it.settlementCycle.toLowerCase().includes(kw) ||
        it.pointCode.toLowerCase().includes(kw),
    );
  }, [flatItems, keyword]);

  const visibleGroups = useMemo(() => {
    const kw = keyword.trim().toLowerCase();
    if (!kw) return groups;
    return groups.filter(
      g =>
        (g.cityName || '').toLowerCase().includes(kw) ||
        (g.projectName || '').toLowerCase().includes(kw) ||
        (g.settlementCycles || '').toLowerCase().includes(kw),
    );
  }, [groups, keyword]);

  // 计算真正发生变更且有效的草稿项
  const dirtyEntries = useMemo(() => {
    const valid: Array<{ item: FlatPriceTaskItem; newPrice: string }> = [];
    const invalidIds: string[] = [];
    for (const item of flatItems) {
      const idKey = String(item.id);
      if (!(idKey in priceDrafts)) continue;
      const draftVal = priceDrafts[idKey];
      const parsed = normalizePriceString(draftVal);
      if (!parsed.valid) {
        invalidIds.push(idKey);
        continue;
      }
      if (parsed.formatted !== item.priceCap) {
        valid.push({ item, newPrice: parsed.formatted });
      }
    }
    return { valid, invalidIds };
  }, [flatItems, priceDrafts]);

  const handlePriceInputChange = (item: FlatPriceTaskItem, nextVal: string) => {
    const idKey = String(item.id);
    setPriceDrafts(prev => {
      const normalized = normalizePriceString(nextVal);
      if (normalized.valid && normalized.formatted === item.priceCap) {
        const copy = { ...prev };
        delete copy[idKey];
        return copy;
      }
      return { ...prev, [idKey]: nextVal };
    });
  };

  const handleApplyBulkPrice = () => {
    const parsed = normalizePriceString(bulkPriceInput);
    if (!parsed.valid) {
      setError('批量单价上限须为大于 0 且最多两位小数的数字');
      return;
    }
    setError('');
    setPriceDrafts(prev => {
      const next = { ...prev };
      const idSet = new Set(selectedItemIds);
      for (const item of flatItems) {
        const idKey = String(item.id);
        if (!idSet.has(idKey)) continue;
        if (parsed.formatted === item.priceCap) {
          delete next[idKey];
        } else {
          next[idKey] = parsed.formatted;
        }
      }
      return next;
    });
    setBulkPriceInput('');
  };

  const handleBatchSavePrices = async () => {
    if (savingBatch) return;
    if (dirtyEntries.invalidIds.length > 0) {
      setError(`有 ${dirtyEntries.invalidIds.length} 条修改的单价格式无效（须大于 0 且最多两位小数），请先修正`);
      return;
    }
    if (dirtyEntries.valid.length === 0) return;

    setSavingBatch(true);
    setError('');
    try {
      const resp = await apiFetch('/api/parttime/price-task/batch-update', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          items: dirtyEntries.valid.map(({ item, newPrice }) => ({
            task_id: item.id,
            price_cap: newPrice,
            daily_dates: item.dailyDates,
            project_name: item.projectName,
            city_name: item.cityName,
            point_name: item.pointName,
            settlement_cycle: item.settlementCycle,
            old_price_cap: item.priceCap,
          })),
        }),
      });
      if (resp.status === 401) {
        setNeedsAuth(true);
        const body = await resp.json().catch(() => ({}));
        throw new Error(body?.detail || '新蓝橙登录已失效，请重新登录');
      }
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        throw new Error(typeof data.detail === 'string' ? data.detail : '批量保存单价失败');
      }
      const okCount = Number(data.success_count || 0);
      const failCount = Number(data.failed_count || 0);
      if (failCount > 0) {
        const failedMsgs = (data.results || [])
          .filter((r: ActionResultItem) => !r.ok)
          .slice(0, 3)
          .map((r: ActionResultItem) => `${r.label}: ${r.message}`)
          .join('；');
        setError(`批量保存完成：成功 ${okCount} 条，失败 ${failCount} 条（${failedMsgs}）`);
      } else {
        showTempNotice(`已成功批量更新 ${okCount} 条站点单价上限`);
      }
      await loadWorkbench();
    } catch (err) {
      setError(err instanceof Error ? err.message : '批量保存单价失败');
    } finally {
      setSavingBatch(false);
    }
  };

  const handleConfirmGroupsExecute = async () => {
    if (!confirmModalGroups || !confirmModalGroups.length || confirming) return;
    setConfirming(true);
    setError('');
    try {
      const resp = await apiFetch('/api/parttime/price-task/batch-confirm', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          groups: confirmModalGroups.map(g => ({
            month: g.priceMonth,
            project_code: g.projectCode,
            project_name: g.projectName,
            city_id: g.cityId,
            city_name: g.cityName,
          })),
        }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        throw new Error(typeof data.detail === 'string' ? data.detail : '确认任务失败');
      }
      setConfirmModalGroups(null);
      if (Number(data.failed_count || 0) > 0) {
        setError(`确认结果：成功 ${data.success_count} 个城市，失败 ${data.failed_count} 个`);
      } else {
        showTempNotice(`已确认 ${data.success_count} 个城市价格任务，已生成价格提审`);
      }
      await loadWorkbench();
    } catch (err) {
      setError(err instanceof Error ? err.message : '确认任务失败');
    } finally {
      setConfirming(false);
    }
  };

  const handleDownloadTemplate = async (mode: 'blank' | 'current' | 'prev_month', useMainMonth = false) => {
    if (downloadingMode) return;
    const targetMonth = useMainMonth ? month : importMonth;
    const parsedWeek = parseWeekSegmentsClient(useMainMonth ? '' : weekText, targetMonth);
    if (!useMainMonth && parsedWeek.error) {
      setWeekError(parsedWeek.error);
      return;
    }
    setDownloadingMode(mode);
    setError('');
    setPreviewError('');
    try {
      const resp = await apiFetch('/api/parttime/price-task/template', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          mode,
          month: targetMonth,
          week_segments: parsedWeek.segments,
          project_codes: (useMainMonth ? projectCode : tplProjectCode) ? [useMainMonth ? projectCode : tplProjectCode] : [],
          city_ids: useMainMonth && cityId ? [cityId] : [],
          default_cycle: mode === 'blank' ? tplDefaultCycle : '',
        }),
      });
      if (resp.status === 401) {
        setNeedsAuth(true);
        const body = await resp.json().catch(() => ({}));
        throw new Error(body?.detail || '新蓝橙登录已失效，请重新登录');
      }
      if (!resp.ok) {
        const body = await resp.json().catch(() => ({}));
        throw new Error(typeof body.detail === 'string' ? body.detail : '模板导出失败');
      }
      const blob = await resp.blob();
      const cd = resp.headers.get('Content-Disposition') || '';
      const match = /filename\*=UTF-8''([^;]+)/i.exec(cd);
      const filename = match ? decodeURIComponent(match[1]) : `蓝橙价格任务_${targetMonth}.xlsx`;
      await saveDownloadBlob(blob, filename);
      showTempNotice(`已导出：${filename}`);
    } catch (err) {
      const msg = err instanceof Error ? err.message : '导出失败';
      if (importDrawerOpen) setPreviewError(msg);
      else setError(msg);
    } finally {
      setDownloadingMode('');
    }
  };

  const handleImportMonthChange = (nextMonth: string) => {
    if (!nextMonth) return;
    setImportMonth(nextMonth);
    const defSegs = defaultWeekSegmentsForMonth(nextMonth);
    setWeekText(formatWeekSegmentsShort(defSegs));
    setWeekError(null);
    setPreviewData(null);
    setApplyResults(null);
  };

  const parsedImportWeek = useMemo(
    () => parseWeekSegmentsClient(weekText, importMonth),
    [weekText, importMonth],
  );

  const handleUploadPreview = async (file: File) => {
    setSelectedFileName(file.name);
    setPreviewing(true);
    setPreviewError('');
    setApplyResults(null);
    try {
      const form = new FormData();
      form.append('file', file);
      form.append('month', importMonth);
      if (weekText.trim()) {
        form.append('week_segments_text', weekText.trim());
      }
      const resp = await apiFetch('/api/parttime/price-task/preview', {
        method: 'POST',
        body: form,
      });
      if (resp.status === 401) {
        setNeedsAuth(true);
        const body = await resp.json().catch(() => ({}));
        throw new Error(body?.detail || '新蓝橙登录已失效，请重新登录');
      }
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        throw new Error(typeof data.detail === 'string' ? data.detail : 'Excel 解析失败');
      }
      const parsed: PreviewResponse = data;
      setPreviewData(parsed);
      setImportMonth(parsed.month);
      if (parsed.week_segments_text) {
        setWeekText(parsed.week_segments_text);
        setWeekError(null);
      }
      setCheckedCreateKeys(parsed.create_groups.map(g => g.key));
      setCheckedAddKeys(parsed.add_station_groups.map(g => g.key));
      setCheckedUpdateKeys(parsed.update_items.map(u => u.key));
      setExpandedGroupKeys([]);
      setWizardConfirmedDone(false);
      setWizardStep(2);
    } catch (err) {
      setPreviewData(null);
      setPreviewError(err instanceof Error ? err.message : 'Excel 解析失败');
    } finally {
      setPreviewing(false);
      if (fileInputRef.current) fileInputRef.current.value = '';
    }
  };

  const handleApplyImport = async () => {
    if (!previewData || applyingImport) return;
    const targetCreate = previewData.create_groups.filter(g => checkedCreateKeys.includes(g.key));
    const targetAdd = previewData.add_station_groups.filter(g => checkedAddKeys.includes(g.key));
    const targetUpdate = previewData.update_items.filter(u => checkedUpdateKeys.includes(u.key));
    if (!targetCreate.length && !targetAdd.length && !targetUpdate.length) {
      setPreviewError('请至少勾选一项要执行的新建、补录或改价操作');
      return;
    }
    setApplyingImport(true);
    setPreviewError('');
    try {
      const resp = await apiFetch('/api/parttime/price-task/apply-import', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          month: previewData.month,
          week_segments: previewData.week_segments,
          auto_confirm: autoConfirmOnApply,
          create_groups: targetCreate.map(g => ({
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
          add_station_groups: targetAdd.map(g => ({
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
          update_items: targetUpdate.map(u => ({
            task_id: u.task_id,
            price_cap: u.price_cap,
            daily_dates: u.daily_dates,
            project_name: u.project_name,
            city_name: u.city_name,
            point_name: u.point_name,
            settlement_cycle: u.settlement_cycle,
            old_price_cap: u.old_price_cap,
          })),
        }),
      });
      const data: ApplyImportResponse = await resp.json().catch(() => ({} as ApplyImportResponse));
      if (!resp.ok) {
        throw new Error(typeof (data as unknown as { detail?: string }).detail === 'string'
          ? (data as unknown as { detail: string }).detail
          : '执行批量变更失败');
      }
      setApplyResults(data);
      setWizardConfirmedDone(Boolean(data.auto_confirm && !(data.pending_confirm_groups?.length)));
      setWizardStep(3);
      if (previewData.month !== month) {
        setMonth(previewData.month);
        await loadWorkbench({ month: previewData.month });
      } else {
        await loadWorkbench();
      }
    } catch (err) {
      setPreviewError(err instanceof Error ? err.message : '执行批量变更失败');
    } finally {
      setApplyingImport(false);
    }
  };

  const handleConfirmPendingInWizard = async () => {
    const targets = applyResults?.pending_confirm_groups || [];
    if (!targets.length || confirmingInWizard) return;
    setConfirmingInWizard(true);
    setPreviewError('');
    try {
      const resp = await apiFetch('/api/parttime/price-task/batch-confirm', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          groups: targets.map(g => ({
            month: g.month,
            project_code: g.project_code,
            project_name: g.project_name,
            city_id: g.city_id,
            city_name: g.city_name,
          })),
        }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        throw new Error(typeof data.detail === 'string' ? data.detail : '批量确认失败');
      }
      const confirmItems: ActionResultItem[] = Array.isArray(data.results)
        ? data.results.map((r: ActionResultItem) => ({ ...r, action: 'confirm' }))
        : [];
      setApplyResults(prev =>
        prev
          ? {
              ...prev,
              confirmed_count: (prev.confirmed_count || 0) + Number(data.success_count || 0),
              pending_confirm_groups: Number(data.failed_count || 0) > 0 ? prev.pending_confirm_groups : [],
              results: [...prev.results, ...confirmItems],
            }
          : prev,
      );
      if (Number(data.failed_count || 0) === 0) {
        setWizardConfirmedDone(true);
        showTempNotice(`已完成 ${data.success_count} 个城市价格任务确认，已生成价格提审`);
      } else {
        setPreviewError(`部分城市确认失败：成功 ${data.success_count}，失败 ${data.failed_count}`);
      }
      await loadWorkbench();
    } catch (err) {
      setPreviewError(err instanceof Error ? err.message : '批量确认失败');
    } finally {
      setConfirmingInWizard(false);
    }
  };

  const openImportDrawer = () => {
    setImportMonth(month);
    setWeekText(weekSummaryText || formatWeekSegmentsShort(defaultWeekSegmentsForMonth(month)));
    setWeekError(null);
    setPreviewError('');
    setPreviewData(null);
    setApplyResults(null);
    setSelectedFileName('');
    setAutoConfirmOnApply(false);
    setWizardConfirmedDone(false);
    setWizardStep(1);
    setImportDrawerOpen(true);
  };

  const toggleExpandGroup = (key: string) => {
    setExpandedGroupKeys(prev => (prev.includes(key) ? prev.filter(k => k !== key) : [...prev, key]));
  };

  const allVisibleItemsSelected =
    visibleItems.length > 0 && visibleItems.every(it => selectedItemIds.includes(String(it.id)));

  const toggleAllVisibleItems = () => {
    if (allVisibleItemsSelected) {
      const visibleSet = new Set(visibleItems.map(it => String(it.id)));
      setSelectedItemIds(prev => prev.filter(id => !visibleSet.has(id)));
    } else {
      setSelectedItemIds(prev => {
        const merged = new Set(prev);
        visibleItems.forEach(it => merged.add(String(it.id)));
        return Array.from(merged);
      });
    }
  };

  const unconfirmedVisibleGroups = useMemo(
    () => visibleGroups.filter(g => g.status !== 2),
    [visibleGroups],
  );

  const errorPreviewRows = useMemo(
    () => (previewData ? previewData.rows.filter(r => r.status === 'error') : []),
    [previewData],
  );

  const totalSelectedImportActions =
    checkedCreateKeys.length + checkedAddKeys.length + checkedUpdateKeys.length;

  const hasFilters = Boolean(projectCode || cityId || cycleFilter || statusFilter !== '' || keyword.trim());

  return (
    <section className="pa-page" aria-label="价格任务管理">
      <div className="wbx-card pa-shell">
        {/* 顶栏 */}
        <header className="pa-header">
          <div className="pa-header__lead">
            <span className="pa-header__icon" aria-hidden="true">
              <ClipboardList size={17} />
            </span>
            <div className="pa-header__titles">
              <div className="pa-header__title-row">
                <h2>任务价格</h2>
                <span className="pa-badge pa-badge--source">蓝橙实时直连</span>
                <span className="pa-meta-pill is-primary tabular-nums">
                  <strong>{summary.group_count}</strong> 城 · <strong>{summary.total_items}</strong> 条站点任务
                </span>
                {summary.unconfirmed_groups > 0 && (
                  <span className="pa-meta-pill tabular-nums" style={{ color: '#b45309' }}>
                    待确认 <strong>{summary.unconfirmed_groups}</strong> 城
                  </span>
                )}
                {weekSummaryText && (
                  <span className="pa-badge pa-badge--range tabular-nums" title="当月周结周期">
                    <CalendarRange size={11.5} aria-hidden="true" />
                    <span>{weekSummaryText}</span>
                  </span>
                )}
              </div>
              <p>跨城市同屏批量调价、一键确认提审，支持自定义周结周期与 Excel 智能导入/回导更新</p>
            </div>
          </div>

          <div className="pa-header__actions">
            {summary.unconfirmed_groups > 0 && (
              <button
                type="button"
                className="wbx-btn wbx-btn--sm"
                style={{
                  borderColor: '#f59e0b',
                  background: '#fffbeb',
                  color: '#b45309',
                  fontWeight: 600,
                }}
                onClick={() => {
                  const pending = groups.filter(g => g.status !== 2);
                  if (pending.length) setConfirmModalGroups(pending);
                }}
              >
                <ShieldCheck size={13} />
                <span>一键批量确认 ({summary.unconfirmed_groups} 城)</span>
              </button>
            )}
            <button
              type="button"
              className="wbx-btn wbx-btn--sm"
              disabled={loading}
              onClick={() => void loadWorkbench()}
            >
              <RefreshCw size={13} className={loading ? 'animate-spin' : ''} />
              <span>刷新</span>
            </button>
            <button
              type="button"
              className="wbx-btn wbx-btn--sm"
              disabled={Boolean(downloadingMode) || loading || flatItems.length === 0}
              onClick={() => void handleDownloadTemplate('current', true)}
              title="将当前筛选范围已建任务导出为 8 列 Excel，修改单价后直接回导更新"
            >
              {downloadingMode === 'current' ? (
                <Loader2 size={13} className="animate-spin" />
              ) : (
                <Download size={13} />
              )}
              <span>导出当前表</span>
            </button>
            <button
              type="button"
              className="wbx-btn wbx-btn--sm wbx-btn--primary"
              onClick={openImportDrawer}
            >
              <FileSpreadsheet size={13} />
              <span>批量新建 / 导入改价</span>
            </button>
          </div>
        </header>

        {/* 筛选与视图切换栏 */}
        <div className="pa-toolbar">
          <div className="pa-toolbar__group">
            <WorkbenchDatePicker
              mode="month"
              compact
              prefixLabel="月份"
              placeholder="选择月份"
              ariaLabel="按月份筛选价格任务"
              value={month}
              onChange={next => {
                if (!next) return;
                setMonth(next);
                void loadWorkbench({ month: next });
              }}
            />

            <select
              aria-label="按项目筛选"
              value={projectCode}
              onChange={e => {
                const next = e.target.value;
                setProjectCode(next);
                setCityId('');
                void loadWorkbench({ projectCode: next, cityId: '' });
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
                void loadWorkbench({ cityId: next });
              }}
              className="pa-select"
            >
              <option value="">全部城市</option>
              {filteredCities.map(c => (
                <option key={c.id} value={c.id}>
                  {c.name}
                </option>
              ))}
            </select>

            <select
              aria-label="按结算周期筛选"
              value={cycleFilter}
              onChange={e => {
                const next = e.target.value;
                setCycleFilter(next);
                void loadWorkbench({ cycleFilter: next });
              }}
              className="pa-select pa-select--sm"
            >
              <option value="">全部周期</option>
              {cycleOptions.map(c => (
                <option key={c} value={c}>
                  {c}
                </option>
              ))}
            </select>

            <select
              aria-label="按状态筛选"
              value={statusFilter}
              onChange={e => {
                const next = e.target.value;
                setStatusFilter(next);
                void loadWorkbench({ statusFilter: next });
              }}
              className="pa-select pa-select--sm"
            >
              <option value="">全部状态</option>
              {statusOptions.map(s => (
                <option key={s.value} value={String(s.value)}>
                  {s.label}
                </option>
              ))}
            </select>
          </div>

          <div className="pa-toolbar__search">
            <div className="pa-search-box">
              <Search size={13.5} className="pa-search-box__icon" aria-hidden="true" />
              <input
                type="text"
                value={keyword}
                onChange={e => setKeyword(e.target.value)}
                placeholder="实时过滤站点 / 城市 / 项目…"
                className="pa-search-box__input"
              />
              {keyword && (
                <button
                  type="button"
                  className="pa-search-box__clear"
                  aria-label="清空搜索词"
                  onClick={() => setKeyword('')}
                >
                  <X size={12} />
                </button>
              )}
            </div>

            {hasFilters && (
              <button
                type="button"
                className="wbx-btn wbx-btn--sm"
                onClick={() => {
                  setProjectCode('');
                  setCityId('');
                  setCycleFilter('');
                  setStatusFilter('');
                  setKeyword('');
                  void loadWorkbench({ projectCode: '', cityId: '', cycleFilter: '', statusFilter: '' });
                }}
              >
                <RotateCcw size={12} />
                <span>重置</span>
              </button>
            )}

            <div className="pt-view-switch" role="tablist" aria-label="任务视图模式">
              <button
                type="button"
                role="tab"
                aria-selected={viewMode === 'flat'}
                className={`pt-view-switch__btn${viewMode === 'flat' ? ' is-active' : ''}`}
                onClick={() => setViewMode('flat')}
              >
                <List size={13} />
                <span>站点平铺改价</span>
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={viewMode === 'groups'}
                className={`pt-view-switch__btn${viewMode === 'groups' ? ' is-active' : ''}`}
                onClick={() => setViewMode('groups')}
              >
                <Layers size={13} />
                <span>城市汇总 ({groups.length})</span>
              </button>
            </div>
          </div>
        </div>

        {/* 提示与告警 */}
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

        {/* 跨城市批量设价条（勾选站点时显示） */}
        {viewMode === 'flat' && selectedItemIds.length > 0 && (
          <div className="pt-action-bar">
            <div className="pt-action-bar__left">
              <span>
                已勾选 <strong>{selectedItemIds.length}</strong> 条站点任务，批量设单价上限为：
              </span>
              <input
                type="text"
                value={bulkPriceInput}
                onChange={e => setBulkPriceInput(e.target.value)}
                onKeyDown={e => {
                  if (e.key === 'Enter') handleApplyBulkPrice();
                }}
                placeholder="如 6.5"
                className="pt-price-input"
              />
              <button
                type="button"
                className="wbx-btn wbx-btn--sm wbx-btn--primary"
                onClick={handleApplyBulkPrice}
              >
                应用到已选
              </button>
            </div>
            <div className="pt-action-bar__right">
              <button
                type="button"
                className="wbx-btn wbx-btn--sm"
                onClick={() => setSelectedItemIds([])}
              >
                取消勾选
              </button>
            </div>
          </div>
        )}

        {/* 待保存改价条（存在表内编辑草稿时显示） */}
        {viewMode === 'flat' && (dirtyEntries.valid.length > 0 || dirtyEntries.invalidIds.length > 0) && (
          <div className="pt-action-bar is-dirty">
            <div className="pt-action-bar__left">
              <AlertCircle size={15} color="#d97706" />
              <span>
                当前有 <strong>{dirtyEntries.valid.length}</strong> 项待提交改价
                {dirtyEntries.invalidIds.length > 0 && (
                  <span style={{ color: '#dc2626', marginLeft: 8 }}>
                    （另有 {dirtyEntries.invalidIds.length} 项格式无效）
                  </span>
                )}
              </span>
            </div>
            <div className="pt-action-bar__right">
              <button
                type="button"
                className="wbx-btn wbx-btn--sm"
                disabled={savingBatch}
                onClick={() => setPriceDrafts({})}
              >
                <RotateCcw size={12.5} />
                <span>撤销修改</span>
              </button>
              <button
                type="button"
                className="wbx-btn wbx-btn--sm wbx-btn--primary"
                disabled={savingBatch || dirtyEntries.valid.length === 0 || dirtyEntries.invalidIds.length > 0}
                onClick={() => void handleBatchSavePrices()}
              >
                {savingBatch ? <Loader2 size={13} className="animate-spin" /> : <Save size={13} />}
                <span>{savingBatch ? '正在批量提交…' : `一键批量保存 (${dirtyEntries.valid.length})`}</span>
              </button>
            </div>
          </div>
        )}

        {/* 城市汇总批量确认条 */}
        {viewMode === 'groups' && selectedGroupKeys.length > 0 && (
          <div className="pt-action-bar">
            <div className="pt-action-bar__left">
              <span>
                已选择 <strong>{selectedGroupKeys.length}</strong> 个待确认城市任务组
              </span>
            </div>
            <div className="pt-action-bar__right">
              <button
                type="button"
                className="wbx-btn wbx-btn--sm"
                onClick={() => setSelectedGroupKeys([])}
              >
                取消勾选
              </button>
              <button
                type="button"
                className="wbx-btn wbx-btn--sm wbx-btn--primary"
                onClick={() => {
                  const chosen = groups.filter(g =>
                    selectedGroupKeys.includes(`${g.projectCode}|${g.cityId}`),
                  );
                  if (chosen.length) setConfirmModalGroups(chosen);
                }}
              >
                <ShieldCheck size={13} />
                <span>批量确认任务 ({selectedGroupKeys.length})</span>
              </button>
            </div>
          </div>
        )}

        {/* 主表格区域 */}
        <div className="pa-table-wrap">
          {loading && flatItems.length === 0 ? (
            <div className="p-3">
              <SkeletonRows rows={7} columns={7} label="正在加载新蓝橙跨城市价格任务" />
            </div>
          ) : viewMode === 'flat' ? (
            <table className="pa-table">
              <thead>
                <tr>
                  <th style={{ width: 38 }}>
                    <input
                      type="checkbox"
                      aria-label="全选当前显示站点"
                      checked={allVisibleItemsSelected}
                      onChange={toggleAllVisibleItems}
                    />
                  </th>
                  <th>城市 / 项目</th>
                  <th>站点名称</th>
                  <th>结算周期</th>
                  <th className="is-num" style={{ width: 195 }}>
                    单价上限（元，可直接改）
                  </th>
                  <th>状态</th>
                  <th>更新时间 / 确认时间</th>
                </tr>
              </thead>
              <tbody>
                {visibleItems.length === 0 ? (
                  <tr>
                    <td colSpan={7} className="pa-empty-cell">
                      <div className="pa-empty">
                        <ClipboardList size={24} />
                        <strong>{month} 当前筛选条件下暂无价格任务</strong>
                        <p>
                          可点击右上角「批量新建 / 导入改价」一键复用上月配置或上传 Excel 创建本月任务。
                        </p>
                      </div>
                    </td>
                  </tr>
                ) : (
                  visibleItems.map(item => {
                    const idKey = String(item.id);
                    const hasDraft = idKey in priceDrafts;
                    const displayVal = hasDraft ? priceDrafts[idKey] : item.priceCap;
                    const parsed = hasDraft ? normalizePriceString(displayVal) : { valid: true, formatted: item.priceCap };
                    const isDirty = hasDraft && parsed.valid && parsed.formatted !== item.priceCap;
                    const isInvalid = hasDraft && !parsed.valid;
                    const isChecked = selectedItemIds.includes(idKey);

                    return (
                      <tr key={idKey} className={isDirty ? 'pt-row-dirty' : undefined}>
                        <td>
                          <input
                            type="checkbox"
                            checked={isChecked}
                            onChange={() =>
                              setSelectedItemIds(prev =>
                                prev.includes(idKey) ? prev.filter(x => x !== idKey) : [...prev, idKey],
                              )
                            }
                          />
                        </td>
                        <td>
                          <div className="pa-cell-city">{item.cityName || '—'}</div>
                          <div className="pa-cell-sub">{item.projectName || '—'}</div>
                        </td>
                        <td>
                          <div className="pa-cell-station" title={item.pointName}>
                            {item.pointName || item.pointCode || '—'}
                          </div>
                        </td>
                        <td>
                          <span className="pa-cycle-tag">{item.settlementCycle || '—'}</span>
                        </td>
                        <td className="is-num">
                          <div style={{ display: 'inline-flex', alignItems: 'center', justifyContent: 'flex-end' }}>
                            {isDirty && <span className="pt-old-price">¥{item.priceCap}</span>}
                            <input
                              type="text"
                              aria-label={`${item.pointName} 单价上限`}
                              value={displayVal}
                              onChange={e => handlePriceInputChange(item, e.target.value)}
                              className={`pt-price-input${isDirty ? ' is-dirty' : ''}${isInvalid ? ' is-invalid' : ''}`}
                            />
                          </div>
                        </td>
                        <td>
                          <span className={statusPillClass(item.status)}>
                            {item.statusName || '—'}
                          </span>
                        </td>
                        <td className="tabular-nums" style={{ color: 'var(--wbx-text-muted)' }}>
                          {formatDateTime(item.confirmedAt || item.createdAt)}
                        </td>
                      </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          ) : (
            <table className="pa-table">
              <thead>
                <tr>
                  <th style={{ width: 38 }}>
                    <input
                      type="checkbox"
                      aria-label="全选待确认城市"
                      disabled={unconfirmedVisibleGroups.length === 0}
                      checked={
                        unconfirmedVisibleGroups.length > 0 &&
                        unconfirmedVisibleGroups.every(g =>
                          selectedGroupKeys.includes(`${g.projectCode}|${g.cityId}`),
                        )
                      }
                      onChange={() => {
                        const allKeys = unconfirmedVisibleGroups.map(g => `${g.projectCode}|${g.cityId}`);
                        const allSelected = allKeys.every(k => selectedGroupKeys.includes(k));
                        setSelectedGroupKeys(allSelected ? [] : allKeys);
                      }}
                    />
                  </th>
                  <th>月份</th>
                  <th>项目名称</th>
                  <th>城市名称</th>
                  <th>结算周期</th>
                  <th className="is-num">站点数</th>
                  <th>状态</th>
                  <th>创建时间</th>
                  <th style={{ width: 170 }}>操作</th>
                </tr>
              </thead>
              <tbody>
                {visibleGroups.length === 0 ? (
                  <tr>
                    <td colSpan={9} className="pa-empty-cell">
                      <div className="pa-empty">
                        <Layers size={24} />
                        <strong>{month} 暂无城市任务组</strong>
                        <p>点击右上角「批量新建 / 导入改价」快速初始化本月任务。</p>
                      </div>
                    </td>
                  </tr>
                ) : (
                  visibleGroups.map(g => {
                    const gKey = `${g.projectCode}|${g.cityId}`;
                    const isUnconfirmed = g.status !== 2;
                    return (
                      <tr key={gKey}>
                        <td>
                          <input
                            type="checkbox"
                            disabled={!isUnconfirmed}
                            checked={selectedGroupKeys.includes(gKey)}
                            onChange={() =>
                              setSelectedGroupKeys(prev =>
                                prev.includes(gKey) ? prev.filter(x => x !== gKey) : [...prev, gKey],
                              )
                            }
                          />
                        </td>
                        <td className="tabular-nums">{g.priceMonth}</td>
                        <td>{g.projectName}</td>
                        <td style={{ fontWeight: 600 }}>{g.cityName}</td>
                        <td>{g.settlementCycles || '—'}</td>
                        <td className="is-num tabular-nums">{g.detailCount ?? '—'}</td>
                        <td>
                          <span className={statusPillClass(g.status)}>
                            {g.statusName || '未知'}
                          </span>
                        </td>
                        <td className="tabular-nums" style={{ color: 'var(--wbx-text-muted)' }}>
                          {formatDateTime(g.createdAt)}
                        </td>
                        <td>
                          <div style={{ display: 'inline-flex', gap: 6 }}>
                            <button
                              type="button"
                              className="wbx-btn wbx-btn--sm"
                              onClick={() => {
                                setProjectCode(g.projectCode);
                                setCityId(g.cityId);
                                setViewMode('flat');
                                void loadWorkbench({ projectCode: g.projectCode, cityId: g.cityId });
                              }}
                            >
                              调价明细
                            </button>
                            {isUnconfirmed && (
                              <button
                                type="button"
                                className="wbx-btn wbx-btn--sm wbx-btn--primary"
                                onClick={() => setConfirmModalGroups([g])}
                              >
                                确认
                              </button>
                            )}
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

        {/* 底栏统计 */}
        <footer className="pa-footer">
          <div className="pa-footer__meta tabular-nums">
            <span>
              当前显示 <strong>{viewMode === 'flat' ? visibleItems.length : visibleGroups.length}</strong> /{' '}
              {viewMode === 'flat' ? flatItems.length : groups.length}{' '}
              {viewMode === 'flat' ? '条站点任务' : '个城市任务组'}
            </span>
            <span>
              已确认 {summary.confirmed_items} 条 · 未确认 {summary.unconfirmed_items} 条
            </span>
          </div>
          <div style={{ fontSize: 12, color: 'var(--wbx-text-muted)' }}>
            提示：在平铺表中直接修改单价上限数字，或勾选多站批量设价后点击「一键批量保存」
          </div>
        </footer>
      </div>

      {/* 批量新建 / 模板导出 / 智能导入改价 3 步聚焦向导抽屉 */}
      {importDrawerOpen && (
        <WorkbenchDrawer
          onClose={() => setImportDrawerOpen(false)}
          title="批量新建任务 / Excel 智能改价向导"
          wide
          bodyClassName="pt-wizard-drawer-body"
        >
          {/* 顶部 3 步进度条 */}
          <div className="pt-stepper" role="navigation" aria-label="导入步骤">
            <button
              type="button"
              className={`pt-step${wizardStep === 1 ? ' is-active' : ' is-done is-clickable'}`}
              onClick={() => setWizardStep(1)}
            >
              <span className="pt-step__num">{wizardStep > 1 ? <Check size={12} /> : '1'}</span>
              <span>准备模板与上传</span>
            </button>
            <span className="pt-step-sep" />
            <button
              type="button"
              disabled={!previewData}
              className={`pt-step${
                wizardStep === 2
                  ? ' is-active'
                  : wizardStep > 2
                    ? ' is-done is-clickable'
                    : previewData
                      ? ' is-clickable'
                      : ''
              }`}
              onClick={() => {
                if (previewData) setWizardStep(2);
              }}
            >
              <span className="pt-step__num">{wizardStep > 2 ? <Check size={12} /> : '2'}</span>
              <span>智能核对变更</span>
            </button>
            <span className="pt-step-sep" />
            <div className={`pt-step${wizardStep === 3 ? ' is-active' : ''}`}>
              <span className="pt-step__num">3</span>
              <span>执行结果与批量确认</span>
            </div>
          </div>

          {/* 隐藏的文件选择框（Step 1 / Step 2 复用） */}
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

          {/* 中间聚焦内容区 */}
          <div className="pt-wizard-scroll">
            {previewError && (
              <div className="pa-alert is-error">
                <span className="pa-alert__text">
                  <AlertCircle size={14} />
                  <span>{previewError}</span>
                </span>
              </div>
            )}

            {/* ===== STEP 1: 准备模板与上传 ===== */}
            {wizardStep === 1 && (
              <>
                <div className="pt-drawer-section">
                  <div className="pt-drawer-section__head">
                    <div>
                      <div className="pt-drawer-section__title">目标月份与自定义周结周期（全局统一）</div>
                      <div className="pt-drawer-section__sub">
                        支持 1~6 段连续覆盖整月，如：1.1-1.10；1.11-1.17；1.18-1.24；1.25-1.31
                      </div>
                    </div>
                    <WorkbenchDatePicker
                      mode="month"
                      compact
                      prefixLabel="目标月份"
                      value={importMonth}
                      onChange={handleImportMonthChange}
                    />
                  </div>

                  <div>
                    <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
                      <input
                        type="text"
                        value={weekText}
                        onChange={e => {
                          setWeekText(e.target.value);
                          const check = parseWeekSegmentsClient(e.target.value, importMonth);
                          setWeekError(check.error);
                        }}
                        placeholder="如：1.1-1.10；1.11-1.17；1.18-1.24；1.25-1.31"
                        className="pt-week-input"
                      />
                      <button
                        type="button"
                        className="wbx-btn wbx-btn--sm"
                        onClick={() => {
                          const def = formatWeekSegmentsShort(defaultWeekSegmentsForMonth(importMonth));
                          setWeekText(def);
                          setWeekError(null);
                        }}
                      >
                        恢复默认
                      </button>
                    </div>
                    {weekError ? (
                      <div style={{ color: '#dc2626', fontSize: 12, marginTop: 6 }}>{weekError}</div>
                    ) : (
                      <div className="pt-week-chips" style={{ marginTop: 8 }}>
                        {parsedImportWeek.segments.map((seg, idx) => (
                          <span key={idx} className="pt-week-chip">
                            <strong>第{idx + 1}周</strong>
                            <span>
                              {seg.start.slice(5)} ~ {seg.end.slice(5)}
                            </span>
                          </span>
                        ))}
                      </div>
                    )}
                  </div>
                </div>

                <div className="pt-drawer-section">
                  <div className="pt-drawer-section__head">
                    <div>
                      <div className="pt-drawer-section__title">按需导出 8 列标准模板</div>
                      <div className="pt-drawer-section__sub">
                        周结周期仅需填第一行，其余行留空自动继承；每行都填同样兼容
                      </div>
                    </div>
                    <div style={{ display: 'flex', gap: 8 }}>
                      <select
                        value={tplProjectCode}
                        onChange={e => setTplProjectCode(e.target.value)}
                        className="pa-select"
                      >
                        <option value="">全部项目</option>
                        {projects.map(p => (
                          <option key={p.code} value={p.code}>
                            仅 {p.name}
                          </option>
                        ))}
                      </select>
                      <select
                        value={tplDefaultCycle}
                        onChange={e => setTplDefaultCycle(e.target.value)}
                        className="pa-select pa-select--sm"
                        title="仅空白模板生效"
                      >
                        <option value="">默认周期：空</option>
                        {cycleOptions.map(c => (
                          <option key={c} value={c}>
                            预填 {c}
                          </option>
                        ))}
                      </select>
                    </div>
                  </div>

                  <div className="pt-tpl-grid">
                    <button
                      type="button"
                      className="pt-tpl-card"
                      disabled={Boolean(downloadingMode)}
                      onClick={() => void handleDownloadTemplate('prev_month')}
                    >
                      <span className="pt-tpl-card__title">
                        {downloadingMode === 'prev_month' ? <Loader2 size={14} className="animate-spin" /> : <Download size={14} />}
                        复用上月配置模板
                      </span>
                      <span className="pt-tpl-card__desc">
                        带入上月周期与单价，自动切换为 {importMonth} 与当前周结周期
                      </span>
                    </button>

                    <button
                      type="button"
                      className="pt-tpl-card"
                      disabled={Boolean(downloadingMode)}
                      onClick={() => void handleDownloadTemplate('current')}
                    >
                      <span className="pt-tpl-card__title">
                        {downloadingMode === 'current' ? <Loader2 size={14} className="animate-spin" /> : <Download size={14} />}
                        导出本月当前任务
                      </span>
                      <span className="pt-tpl-card__desc">
                        导出 {importMonth} 已建明细，改完单价上限后回传自动差量更新
                      </span>
                    </button>

                    <button
                      type="button"
                      className="pt-tpl-card"
                      disabled={Boolean(downloadingMode)}
                      onClick={() => void handleDownloadTemplate('blank')}
                    >
                      <span className="pt-tpl-card__title">
                        {downloadingMode === 'blank' ? <Loader2 size={14} className="animate-spin" /> : <Download size={14} />}
                        空白系统站点模板
                      </span>
                      <span className="pt-tpl-card__desc">
                        按蓝橙最新站点目录生成空白表，未填单价与周期的行自动跳过
                      </span>
                    </button>
                  </div>
                </div>

                {/* 拖拽/点击上传区 */}
                <div
                  role="button"
                  tabIndex={0}
                  className={`pt-dropzone${isDragOver ? ' is-dragover' : ''}`}
                  onClick={() => {
                    if (!previewing) fileInputRef.current?.click();
                  }}
                  onKeyDown={e => {
                    if ((e.key === 'Enter' || e.key === ' ') && !previewing) {
                      e.preventDefault();
                      fileInputRef.current?.click();
                    }
                  }}
                  onDragOver={e => {
                    e.preventDefault();
                    setIsDragOver(true);
                  }}
                  onDragLeave={() => setIsDragOver(false)}
                  onDrop={e => {
                    e.preventDefault();
                    setIsDragOver(false);
                    const f = e.dataTransfer.files?.[0];
                    if (f && !previewing) void handleUploadPreview(f);
                  }}
                >
                  <span className="pt-dropzone__icon">
                    {previewing ? <Loader2 size={20} className="animate-spin" /> : <Upload size={20} />}
                  </span>
                  <div className="pt-dropzone__title">
                    {previewing
                      ? `正在智能对比解析：${selectedFileName || 'Excel 文件'}…`
                      : '将 Excel 文件拖拽到此处，或点击选择文件'}
                  </div>
                  <div className="pt-dropzone__hint">
                    支持 .xlsx / .xls，系统将自动对比平台现状并拆分为「新建城市」「补录站点」「修改单价」「无变化跳过」
                  </div>
                </div>
              </>
            )}

            {/* ===== STEP 2: 智能核对变更（全高聚焦） ===== */}
            {wizardStep === 2 && previewData && (
              <>
                <div className="pt-stats-strip">
                  <div className="pt-stat-box">
                    <div className="pt-stat-box__label">扫描 / 跳过空行</div>
                    <div className="pt-stat-box__val">
                      {previewData.summary.total_rows} / {previewData.summary.blank_skipped_rows}
                    </div>
                  </div>
                  <div className="pt-stat-box">
                    <div className="pt-stat-box__label">待新建城市</div>
                    <div className="pt-stat-box__val" style={{ color: '#1d4ed8' }}>
                      {previewData.summary.create_group_count}
                    </div>
                  </div>
                  <div className="pt-stat-box">
                    <div className="pt-stat-box__label">待补录城市</div>
                    <div className="pt-stat-box__val" style={{ color: '#0f766e' }}>
                      {previewData.summary.add_station_group_count}
                    </div>
                  </div>
                  <div className="pt-stat-box">
                    <div className="pt-stat-box__label">待修改单价</div>
                    <div className="pt-stat-box__val" style={{ color: '#d97706' }}>
                      {previewData.summary.update_item_count}
                    </div>
                  </div>
                  <div className="pt-stat-box">
                    <div className="pt-stat-box__label">无变化 / 异常</div>
                    <div className="pt-stat-box__val">
                      {previewData.summary.unchanged_count} /{' '}
                      <span style={{ color: previewData.summary.error_rows > 0 ? '#dc2626' : 'inherit' }}>
                        {previewData.summary.error_rows}
                      </span>
                    </div>
                  </div>
                </div>

                <div
                  style={{
                    display: 'flex',
                    flexWrap: 'wrap',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    gap: 8,
                    padding: '8px 12px',
                    borderRadius: 8,
                    background: 'var(--wbx-surface-muted)',
                    fontSize: 12,
                    color: 'var(--wbx-text-muted)',
                  }}
                >
                  <span>
                    文件：<strong>{selectedFileName}</strong> · 生效月份：<strong>{previewData.month}</strong> · 周结周期（
                    {previewData.week_source === 'excel' ? '来自 Excel' : '来自页面配置'}）：
                    <strong>{previewData.week_segments_text}</strong>
                  </span>
                  <button
                    type="button"
                    className="wbx-btn wbx-btn--sm"
                    disabled={previewing}
                    onClick={() => fileInputRef.current?.click()}
                  >
                    <Upload size={12} />
                    <span>重新选择文件</span>
                  </button>
                </div>

                {/* 异常行 */}
                {errorPreviewRows.length > 0 && (
                  <div style={{ border: '1px solid #fecaca', borderRadius: 9, overflow: 'hidden' }}>
                    <div style={{ padding: '7px 12px', background: '#fef2f2', color: '#b91c1c', fontSize: 12.5, fontWeight: 600 }}>
                      异常未通过明细（{errorPreviewRows.length} 行，不会执行）
                    </div>
                    <div style={{ maxHeight: 180, overflowY: 'auto' }}>
                      <table className="pa-table">
                        <thead>
                          <tr>
                            <th style={{ width: 72 }}>行号</th>
                            <th>城市 / 站点</th>
                            <th>周期 / 单价</th>
                            <th>原因</th>
                          </tr>
                        </thead>
                        <tbody>
                          {errorPreviewRows.map(r => (
                            <tr key={r.row_no}>
                              <td>第 {r.row_no} 行</td>
                              <td>
                                {r.city_name} · {r.point_name}
                              </td>
                              <td>
                                {r.cycles.join('/')} · {r.price_cap}
                              </td>
                              <td style={{ color: '#dc2626' }}>{r.errors.join('；')}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </div>
                )}

                {/* 待修改单价清单 */}
                {previewData.update_items.length > 0 && (
                  <div style={{ border: '1px solid #fde68a', borderRadius: 9, overflow: 'hidden' }}>
                    <div style={{ padding: '8px 12px', background: '#fffbeb', color: '#b45309', fontSize: 12.5, fontWeight: 600 }}>
                      待修改单价（已选 {checkedUpdateKeys.length} / {previewData.update_items.length} 条）
                    </div>
                    <div style={{ maxHeight: 260, overflowY: 'auto' }}>
                      <table className="pa-table">
                        <thead>
                          <tr>
                            <th style={{ width: 34 }}>选</th>
                            <th>城市 / 项目</th>
                            <th>站点</th>
                            <th>周期</th>
                            <th>原价 → 新价</th>
                            <th>状态</th>
                          </tr>
                        </thead>
                        <tbody>
                          {previewData.update_items.map(u => (
                            <tr key={u.key}>
                              <td>
                                <input
                                  type="checkbox"
                                  checked={checkedUpdateKeys.includes(u.key)}
                                  onChange={() =>
                                    setCheckedUpdateKeys(prev =>
                                      prev.includes(u.key) ? prev.filter(x => x !== u.key) : [...prev, u.key],
                                    )
                                  }
                                />
                              </td>
                              <td>
                                <span className="pt-city-pill">
                                  <strong>{u.city_name}</strong>
                                  <span className="pt-proj-tag">{u.project_name}</span>
                                </span>
                              </td>
                              <td>{u.point_name}</td>
                              <td>{u.settlement_cycle}</td>
                              <td className="tabular-nums">
                                <span className="pt-old-price">¥{u.old_price_cap}</span>
                                <strong style={{ color: '#b45309' }}>¥{u.price_cap}</strong>
                              </td>
                              <td>{u.status_name || '—'}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </div>
                )}

                {/* 待新建城市清单（支持点击展开全部站点） */}
                {previewData.create_groups.length > 0 && (
                  <div style={{ border: '1px solid var(--wbx-border)', borderRadius: 9, overflow: 'hidden' }}>
                    <div style={{ padding: '8px 12px', background: 'var(--wbx-surface-muted)', fontSize: 12.5, fontWeight: 600 }}>
                      待新建城市（已选 {checkedCreateKeys.length} / {previewData.create_groups.length} 城）
                    </div>
                    <table className="pa-table">
                      <thead>
                        <tr>
                          <th style={{ width: 34 }}>选</th>
                          <th style={{ width: 175 }}>城市 / 项目</th>
                          <th style={{ width: 72 }}>站点数</th>
                          <th>站点明细预览</th>
                          <th style={{ width: 76 }}>展开</th>
                        </tr>
                      </thead>
                      <tbody>
                        {previewData.create_groups.map(g => {
                          const isExpanded = expandedGroupKeys.includes(g.key);
                          return (
                            <React.Fragment key={g.key}>
                              <tr>
                                <td>
                                  <input
                                    type="checkbox"
                                    checked={checkedCreateKeys.includes(g.key)}
                                    onChange={() =>
                                      setCheckedCreateKeys(prev =>
                                        prev.includes(g.key) ? prev.filter(x => x !== g.key) : [...prev, g.key],
                                      )
                                    }
                                  />
                                </td>
                                <td>
                                  <span className="pt-city-pill">
                                    <strong>{g.city_name}</strong>
                                    <span className="pt-proj-tag">{g.project_name}</span>
                                  </span>
                                </td>
                                <td className="tabular-nums">{g.station_count} 站</td>
                                <td style={{ color: 'var(--wbx-text-muted)' }}>
                                  {g.rows
                                    .slice(0, 2)
                                    .map(r => `${r.point_name} (${r.cycles.join('/')} ¥${r.price_cap})`)
                                    .join('；')}
                                  {g.rows.length > 2 ? ` 等 ${g.rows.length} 站` : ''}
                                </td>
                                <td>
                                  <button
                                    type="button"
                                    className="pt-expand-btn"
                                    onClick={() => toggleExpandGroup(g.key)}
                                  >
                                    {isExpanded ? <ChevronUp size={12} /> : <ChevronDown size={12} />}
                                    <span>{isExpanded ? '收起' : '全部'}</span>
                                  </button>
                                </td>
                              </tr>
                              {isExpanded && (
                                <tr>
                                  <td colSpan={5} style={{ padding: '6px 12px 10px' }}>
                                    <div className="pt-substation-list">
                                      {g.rows.map(r => (
                                        <span key={`${g.key}-${r.row_no}`} className="pt-substation-chip">
                                          <span>{r.point_name}</span>
                                          <span style={{ color: 'var(--wbx-text-muted)' }}>{r.cycles.join('/')}</span>
                                          <strong style={{ color: 'var(--wbx-primary)' }}>¥{r.price_cap}</strong>
                                        </span>
                                      ))}
                                    </div>
                                  </td>
                                </tr>
                              )}
                            </React.Fragment>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                )}

                {/* 待补录站点清单 */}
                {previewData.add_station_groups.length > 0 && (
                  <div style={{ border: '1px solid var(--wbx-border)', borderRadius: 9, overflow: 'hidden' }}>
                    <div style={{ padding: '8px 12px', background: 'var(--wbx-surface-muted)', fontSize: 12.5, fontWeight: 600 }}>
                      已有城市补录新站点（已选 {checkedAddKeys.length} / {previewData.add_station_groups.length} 城）
                    </div>
                    <table className="pa-table">
                      <thead>
                        <tr>
                          <th style={{ width: 34 }}>选</th>
                          <th style={{ width: 175 }}>城市 / 项目</th>
                          <th style={{ width: 72 }}>补录数</th>
                          <th>站点预览</th>
                        </tr>
                      </thead>
                      <tbody>
                        {previewData.add_station_groups.map(g => (
                          <tr key={g.key}>
                            <td>
                              <input
                                type="checkbox"
                                checked={checkedAddKeys.includes(g.key)}
                                onChange={() =>
                                  setCheckedAddKeys(prev =>
                                    prev.includes(g.key) ? prev.filter(x => x !== g.key) : [...prev, g.key],
                                  )
                                }
                              />
                            </td>
                            <td>
                              <span className="pt-city-pill">
                                <strong>{g.city_name}</strong>
                                <span className="pt-proj-tag">{g.project_name}</span>
                              </span>
                            </td>
                            <td className="tabular-nums">{g.station_count} 条</td>
                            <td style={{ color: 'var(--wbx-text-muted)' }}>
                              {g.rows
                                .slice(0, 3)
                                .map(r => `${r.point_name} (${r.cycles.join('/')} ¥${r.price_cap})`)
                                .join('；')}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}

                {totalSelectedImportActions === 0 &&
                  previewData.create_groups.length === 0 &&
                  previewData.add_station_groups.length === 0 &&
                  previewData.update_items.length === 0 && (
                    <div className="pa-empty" style={{ padding: '28px 16px' }}>
                      <CheckCircle2 size={26} color="#10b981" />
                      <strong>与平台现状完全一致，无需执行变更</strong>
                      <p>共跳过 {previewData.summary.unchanged_count} 条无变化记录。</p>
                    </div>
                  )}
              </>
            )}

            {/* ===== STEP 3: 执行结果与一键确认闭环 ===== */}
            {wizardStep === 3 && applyResults && (
              <>
                <div className={`pt-result-banner${applyResults.failed_count > 0 ? ' is-partial' : ''}`}>
                  <span className="pt-result-banner__icon">
                    {applyResults.failed_count > 0 ? <AlertCircle size={22} /> : <CheckCircle2 size={22} />}
                  </span>
                  <div>
                    <div style={{ fontSize: 15, fontWeight: 700, color: '#0f172a' }}>
                      {applyResults.failed_count === 0
                        ? `变更全部执行成功（共 ${applyResults.success_count} 项）`
                        : `执行完成：成功 ${applyResults.success_count} 项，失败 ${applyResults.failed_count} 项`}
                    </div>
                    <div style={{ fontSize: 12.5, color: '#475569', marginTop: 3 }}>
                      目标月份：{applyResults.month} · 主工作台数据已同步刷新
                    </div>
                  </div>
                </div>

                {/* 下一步：一键批量确认闭环卡片 */}
                {(applyResults.pending_confirm_groups?.length || 0) > 0 && !wizardConfirmedDone ? (
                  <div className="pt-confirm-cta">
                    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 10 }}>
                      <div>
                        <div style={{ fontSize: 14, fontWeight: 700, color: 'var(--wbx-text)', display: 'flex', alignItems: 'center', gap: 6 }}>
                          <ShieldCheck size={16} color="var(--wbx-primary)" />
                          <span>下一步：批量确认刚创建的 {applyResults.pending_confirm_groups?.length} 个城市</span>
                        </div>
                        <div style={{ fontSize: 12, color: 'var(--wbx-text-muted)', marginTop: 2 }}>
                          当前状态为「未确认」，点击下方按钮直接完成确认并生成价格提审，无需切回蓝橙后台
                        </div>
                      </div>
                      <button
                        type="button"
                        className="wbx-btn wbx-btn--primary"
                        disabled={confirmingInWizard}
                        onClick={() => void handleConfirmPendingInWizard()}
                      >
                        {confirmingInWizard ? <Loader2 size={14} className="animate-spin" /> : <ShieldCheck size={14} />}
                        <span>
                          {confirmingInWizard
                            ? '正在批量确认…'
                            : `一键批量确认这 ${applyResults.pending_confirm_groups?.length} 个城市`}
                        </span>
                      </button>
                    </div>
                    <div className="pt-confirm-cities">
                      {applyResults.pending_confirm_groups?.map(tc => (
                        <span key={`${tc.project_code}|${tc.city_id}`} className="pt-confirm-city-chip">
                          <span>{tc.city_name}</span>
                          <span className="pt-proj-tag">{tc.project_name}</span>
                        </span>
                      ))}
                    </div>
                  </div>
                ) : wizardConfirmedDone ? (
                  <div className="pt-confirm-cta is-done">
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8, color: '#047857', fontWeight: 600, fontSize: 13.5 }}>
                      <CheckCircle2 size={17} />
                      <span>已全部完成确认（共 {applyResults.confirmed_count || 0} 个城市），新蓝橙价格提审已生成</span>
                    </div>
                  </div>
                ) : null}

                {/* 逐项执行明细 */}
                <div className="pt-drawer-section">
                  <div className="pt-drawer-section__title">执行明细（共 {applyResults.results.length} 条）</div>
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                    {applyResults.results.map((r, idx) => (
                      <div
                        key={idx}
                        style={{
                          display: 'flex',
                          alignItems: 'center',
                          justifyContent: 'space-between',
                          gap: 10,
                          padding: '8px 12px',
                          borderRadius: 8,
                          background: 'var(--wbx-surface-muted)',
                          border: `1px solid ${r.ok ? '#a7f3d0' : '#fecaca'}`,
                          fontSize: 12.5,
                        }}
                      >
                        <span style={{ display: 'inline-flex', alignItems: 'center', gap: 7 }}>
                          {r.ok ? <CheckCircle2 size={14} color="#059669" /> : <XCircle size={14} color="#dc2626" />}
                          <span style={{ fontWeight: 500 }}>{r.label}</span>
                        </span>
                        <span style={{ color: r.ok ? '#047857' : '#dc2626', fontSize: 12 }}>{r.message}</span>
                      </div>
                    ))}
                  </div>
                </div>
              </>
            )}
          </div>

          {/* 底部固定操作栏（Sticky Footer） */}
          <div className="pt-wizard-footer">
            {wizardStep === 1 && (
              <>
                <span style={{ fontSize: 12, color: 'var(--wbx-text-muted)' }}>
                  先按需导出模板或直接上传现有 Excel，系统将自动进入第 2 步核对
                </span>
                <div style={{ display: 'flex', gap: 8 }}>
                  <button type="button" className="wbx-btn wbx-btn--sm" onClick={() => setImportDrawerOpen(false)}>
                    关闭
                  </button>
                  <button
                    type="button"
                    className="wbx-btn wbx-btn--sm wbx-btn--primary"
                    disabled={previewing}
                    onClick={() => fileInputRef.current?.click()}
                  >
                    {previewing ? <Loader2 size={13} className="animate-spin" /> : <Upload size={13} />}
                    <span>{previewing ? '正在解析…' : '选择 Excel 上传'}</span>
                  </button>
                </div>
              </>
            )}

            {wizardStep === 2 && previewData && (
              <>
                <div>
                  {checkedCreateKeys.length + checkedAddKeys.length > 0 ? (
                    <label className="pt-auto-confirm-label">
                      <input
                        type="checkbox"
                        checked={autoConfirmOnApply}
                        onChange={e => setAutoConfirmOnApply(e.target.checked)}
                      />
                      <span>创建/补录成功后自动确认（直接生成价格提审）</span>
                    </label>
                  ) : (
                    <span style={{ fontSize: 12, color: 'var(--wbx-text-muted)' }}>
                      将仅执行选中的单价修改，不新建城市任务
                    </span>
                  )}
                </div>
                <div style={{ display: 'flex', gap: 8 }}>
                  <button
                    type="button"
                    className="wbx-btn wbx-btn--sm"
                    disabled={applyingImport}
                    onClick={() => setWizardStep(1)}
                  >
                    <ArrowLeft size={13} />
                    <span>上一步</span>
                  </button>
                  <button
                    type="button"
                    className="wbx-btn wbx-btn--sm wbx-btn--primary"
                    disabled={applyingImport || totalSelectedImportActions === 0}
                    onClick={() => void handleApplyImport()}
                  >
                    {applyingImport ? <Loader2 size={13} className="animate-spin" /> : <Plus size={13} />}
                    <span>
                      {applyingImport
                        ? '正在执行变更…'
                        : autoConfirmOnApply && checkedCreateKeys.length + checkedAddKeys.length > 0
                          ? `执行并自动确认（${totalSelectedImportActions} 项）`
                          : `确认执行所选变更（${totalSelectedImportActions} 项）`}
                    </span>
                  </button>
                </div>
              </>
            )}

            {wizardStep === 3 && (
              <>
                <span style={{ fontSize: 12, color: 'var(--wbx-text-muted)' }}>
                  {(applyResults?.pending_confirm_groups?.length || 0) > 0 && !wizardConfirmedDone
                    ? '提示：也可稍后在主工作台顶栏点击「一键批量确认」'
                    : '所有操作已同步至新蓝橙平台'}
                </span>
                <div style={{ display: 'flex', gap: 8 }}>
                  <button
                    type="button"
                    className="wbx-btn wbx-btn--sm"
                    onClick={() => {
                      setPreviewData(null);
                      setApplyResults(null);
                      setSelectedFileName('');
                      setWizardConfirmedDone(false);
                      setWizardStep(1);
                    }}
                  >
                    继续导入其他文件
                  </button>
                  <button
                    type="button"
                    className="wbx-btn wbx-btn--sm wbx-btn--primary"
                    onClick={() => setImportDrawerOpen(false)}
                  >
                    <Check size={13} />
                    <span>完成并返回工作台</span>
                  </button>
                </div>
              </>
            )}
          </div>
        </WorkbenchDrawer>
      )}

      {/* 确认任务二次弹窗 */}
      {confirmModalGroups && (
        <div className="pt-modal-backdrop" role="dialog" aria-modal="true" aria-label="确认价格任务">
          <div className="pt-modal">
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: 15, fontWeight: 600 }}>
              <ShieldCheck size={18} color="#1d4ed8" />
              <span>确认提交价格任务（共 {confirmModalGroups.length} 个城市）</span>
            </div>
            <div style={{ fontSize: 13, color: 'var(--wbx-text-muted)', lineHeight: 1.55 }}>
              确认后将在新蓝橙平台生成正式价格提审，涉及以下城市任务组：
            </div>
            <div
              style={{
                maxHeight: 180,
                overflowY: 'auto',
                display: 'flex',
                flexDirection: 'column',
                gap: 5,
                padding: '8px 10px',
                borderRadius: 8,
                background: 'var(--wbx-surface-muted)',
                fontSize: 12.5,
              }}
            >
              {confirmModalGroups.map(g => (
                <div key={`${g.projectCode}|${g.cityId}`}>
                  • {g.priceMonth} · {g.projectName} · <strong>{g.cityName}</strong>（{g.detailCount ?? 0} 站）
                </div>
              ))}
            </div>
            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8, marginTop: 4 }}>
              <button
                type="button"
                className="wbx-btn wbx-btn--sm"
                disabled={confirming}
                onClick={() => setConfirmModalGroups(null)}
              >
                取消
              </button>
              <button
                type="button"
                className="wbx-btn wbx-btn--sm wbx-btn--primary"
                disabled={confirming}
                onClick={() => void handleConfirmGroupsExecute()}
              >
                {confirming ? <Loader2 size={13} className="animate-spin" /> : <Check size={13} />}
                <span>{confirming ? '正在确认…' : '确认生成价格提审'}</span>
              </button>
            </div>
          </div>
        </div>
      )}
    </section>
  );
}
