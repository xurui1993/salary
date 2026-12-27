import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  AlertCircle,
  AlertTriangle,
  Archive,
  Check,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  Clock3,
  Copy,
  Download,
  FileSpreadsheet,
  FolderOpen,
  ListChecks,
  Loader2,
  Play,
  RefreshCw,
  RotateCcw,
  RotateCw,
  Scissors,
  Search,
  Square,
  Terminal,
  Trash2,
  Upload,
  Users,
  X,
} from 'lucide-react';
import { buildRecentMonths } from '../lib/workbench';
import { copyTextToClipboard } from '../lib/payrollQueue';
import { businessLogEntries } from '../lib/payrollBusinessLogs';
import { saveDownloadBlob } from '../lib/outputDownload';
import { useStationDirectory } from '../lib/useStationDirectory';
import { WorkbenchDrawer } from './WorkbenchDrawer';
import { StatusHoverPopover, type StatusPopoverModel, type StatusPopoverTone } from './StatusHoverPopover';
import { toneClass, type SemanticTone } from '../lib/statusSemantics';

function fulltimeTone(status: FulltimeTaskItem['status']): { pill: SemanticTone; pop: StatusPopoverTone; label: string } {
  switch (status) {
    case 'completed':
      return { pill: 'success', pop: 'success', label: '已完成' };
    case 'preparing':
      return { pill: 'info', pop: 'active', label: '准备资料' };
    case 'calculating':
      return { pill: 'info', pop: 'active', label: '核算中' };
    case 'queued':
      return { pill: 'neutral', pop: 'waiting', label: '排队中' };
    case 'interrupted':
      return { pill: 'warn', pop: 'muted', label: '已中断' };
    case 'error':
      return { pill: 'danger', pop: 'error', label: '失败' };
    default:
      return { pill: 'neutral', pop: 'muted', label: status };
  }
}

function buildFulltimePopoverModel(task: FulltimeTaskItem): StatusPopoverModel {
  const toneInfo = fulltimeTone(task.status);
  const running = isTaskRunning(task);
  const pct = Number.isFinite(task.progress) ? Math.max(0, Math.min(100, Math.round(task.progress))) : 0;
  const readyMats = (task.materials || []).filter(m => m.status === 'ready').length;
  const totalMats = (task.materials || []).length;
  const totalOrders = resolveTaskTotalOrders(task);

  let elapsedVal = formatDuration(task.timing?.total_seconds);
  if (running && elapsedVal === '—' && task.created_at) {
    const sec = Math.max(0, (Date.now() - new Date(task.created_at).getTime()) / 1000);
    if (Number.isFinite(sec)) elapsedVal = formatDuration(sec);
  }

  const metrics: StatusPopoverModel['metrics'] = [];
  if (task.timing?.download_seconds != null) {
    metrics.push({ label: '资料下载', value: formatDuration(task.timing.download_seconds) });
  }
  if (task.timing?.calc_seconds != null) {
    metrics.push({ label: '核算生成', value: formatDuration(task.timing.calc_seconds) });
  }
  if (totalMats > 0) {
    metrics.push({
      label: '资料齐套',
      value: `${readyMats} / ${totalMats}`,
      tone: readyMats === totalMats ? 'success' : 'accent',
    });
  }
  if (totalOrders != null) {
    metrics.push({ label: '总单量', value: `${formatOrderCountW(totalOrders)}（${totalOrders.toLocaleString('zh-CN')}）` });
  }
  if (task.stats?.riders != null) {
    metrics.push({ label: '发薪人数', value: String(task.stats.riders) });
  }
  const bkItems = Array.isArray(task.audit_backup_items) ? task.audit_backup_items : [];
  const bkLegacy = Array.isArray(task.audit_backups) ? task.audit_backups : [];
  const bkTotal = bkItems.length > 0 ? bkItems.length : bkLegacy.length;
  const bkDone = bkItems.length > 0
    ? bkItems.filter(it => it.status === 'done').length
    : bkLegacy.length;
  const bkErr = bkItems.filter(it => it.status === 'error').length;
  const bkPending = Boolean(task.audit_backups_pending) || bkItems.some(it => it.status === 'running' || it.status === 'pending');
  let bkCurrentNode = '';
  if (bkTotal > 0 || task.audit_backups_pending) {
    if (bkPending) {
      metrics.push({
        label: '核算数据源',
        value: bkTotal > 0 ? `${bkDone} / ${bkTotal} 处理中` : '归档中...',
        tone: 'accent',
      });
      const runningBk = bkItems.find(it => it.status === 'running');
      const bkDetailPart = runningBk?.detail ? `（${runningBk.detail}${runningBk.elapsed_seconds != null ? ` · ${runningBk.elapsed_seconds}s` : ''}）` : '';
      bkCurrentNode = task.audit_backup_current
        ? `正在归档：${task.audit_backup_current}${bkDetailPart}`
        : '正在归档核算数据源...';
    } else if (bkErr > 0) {
      metrics.push({
        label: '核算数据源',
        value: `${bkDone} / ${bkTotal}（${bkErr}项异常）`,
        tone: 'warn',
      });
    } else if (bkTotal > 0) {
      metrics.push({
        label: '核算数据源',
        value: `${bkDone} / ${bkTotal} 已完成`,
        tone: 'success',
      });
    }
  }
  if ((task.warnings?.length || 0) > 0) {
    metrics.push({ label: '注意事项', value: `${task.warnings?.length} 项`, tone: 'warn' });
  }

  return {
    badgeLabel: toneInfo.label,
    tone: toneInfo.pop,
    percent: running && task.status !== 'queued' ? pct : null,
    elapsedLabel: running ? '已用时' : '总耗时',
    elapsedValue: elapsedVal,
    currentNode: bkCurrentNode,
    metrics,
  };
}

function inferCityAndMonthFromFilename(
  filename: string,
  cities: string[],
  months: string[],
): { city?: string; month?: string } {
  const name = String(filename || '').trim();
  if (!name) return {};
  const sortedCities = [...cities].sort((a, b) => b.length - a.length);
  const matchedCity = sortedCities.find(c => c && name.includes(c));
  let matchedMonth: string | undefined;
  const isoMatch = name.match(/(20\d{2})[-._年](\d{1,2})/);
  if (isoMatch) {
    const cand = `${isoMatch[1]}-${isoMatch[2].padStart(2, '0')}`;
    if (months.includes(cand)) matchedMonth = cand;
  }
  if (!matchedMonth) {
    const cnMatch = name.match(/(?:^|[^\d])(\d{1,2})\s*月/);
    if (cnMatch) {
      const mNum = Number(cnMatch[1]);
      if (mNum >= 1 && mNum <= 12) {
        const suffix = `-${String(mNum).padStart(2, '0')}`;
        matchedMonth = months.find(m => m.endsWith(suffix));
      }
    }
  }
  return { city: matchedCity, month: matchedMonth };
}

function formatOrderCountW(val?: number | null): string {
  if (val == null || !Number.isFinite(val) || val < 0) return '—';
  if (val >= 10000) return `${(val / 10000).toFixed(1)}w`;
  return Math.round(val).toLocaleString('zh-CN');
}

function resolveTaskTotalOrders(task: FulltimeTaskItem): number | null {
  const s = task.stats;
  if (!s) return null;
  if (typeof s.bill_total_orders === 'number' && s.bill_total_orders > 0) return s.bill_total_orders;
  if (typeof s.delivery_valid_orders === 'number' && s.delivery_valid_orders > 0) return s.delivery_valid_orders;
  if (typeof s.orders === 'number' && s.orders > 0) return s.orders;
  return null;
}

function todayShanghai(): string {
  const parts = new Intl.DateTimeFormat('en-CA', {
    timeZone: 'Asia/Shanghai',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }).formatToParts(new Date());
  const get = (t: string) => parts.find(p => p.type === t)?.value || '';
  return `${get('year')}-${get('month')}-${get('day')}`;
}

export interface FulltimeTemplateItem {
  filename: string;
  city: string;
  scope: string;
  business_line: string;
  size: number;
  mtime?: number;
  sheet_count?: number;
  uses_all_city_send?: boolean;
  required_datasets?: string[];
  available: boolean;
  error?: string;
}

export interface FulltimeMaterialItem {
  key: string;
  label: string;
  status: 'pending' | 'running' | 'ready' | 'skipped' | 'error';
  elapsed_seconds?: number | null;
  detail?: string;
  filename?: string;
  run_id?: string;
  file_id?: string;
}

export interface FulltimeLiveRefreshRun {
  id: string;
  status: 'running' | 'completed' | 'error';
  progress: number;
  stage?: string;
  targets?: string[];
  created_at?: string;
  started_ts?: number;
  finished_at?: string;
  elapsed_seconds?: number;
  message?: string;
  logs?: Array<{ time?: string; level?: string; text?: string }>;
  result?: {
    date_suffix?: string;
    summary?: string;
    refreshed_sheets?: Record<string, number>;
    renamed_sheets?: Record<string, string>;
    abnormal_summary?: {
      latest_date_n?: string | null;
      updated_rows?: number;
      exit_refreshed?: boolean;
      counts?: {
        abnormal_no_exit?: number;
        abnormal_with_exit?: number;
        normal?: number;
      };
    } | null;
    timing?: {
      fetch_seconds?: number;
      write_seconds?: number;
      total_seconds?: number;
      per_target_seconds?: Record<string, number>;
    };
  } | null;
}

interface FulltimeTaskItem {
  id: string;
  project: string;
  city: string;
  month: string;
  start: string;
  end: string;
  template: string;
  uses_all_city_send?: boolean;
  required_datasets?: string[];
  exclude_separation: boolean;
  skip_payment_binding?: boolean;
  hidden?: boolean;
  warnings?: string[];
  materials?: FulltimeMaterialItem[];
  timing?: {
    download_seconds?: number | null;
    calc_seconds?: number | null;
    total_seconds?: number | null;
  } | null;
  problem_exclude_history?: Array<{
    time: string;
    summary: string;
    logs?: Array<{ text?: string; msg?: string; level?: string }>;
  }>;
  live_refresh_history?: Array<{
    time: string;
    date_suffix?: string;
    targets?: string[];
    summary: string;
  }>;
  live_refresh_runs?: FulltimeLiveRefreshRun[];
  salary_plan_info?: {
    time?: string;
    filename?: string;
    filled_plan_rows?: number;
    filled_date_rows?: number;
    matched_rows?: number;
    total_rows?: number;
  } | null;
  roster_export_file?: string;
  roster_export_filename?: string;
  status: 'queued' | 'preparing' | 'calculating' | 'completed' | 'error' | 'interrupted';
  progress: number;
  current_action: string;
  created_at: string;
  finished_at?: string | null;
  stats?: {
    riders?: number;
    roster_rows?: number;
    bill_total_orders?: number;
    delivery_valid_orders?: number;
    delivery_late_orders?: number;
    excluded_zero_bill_riders?: number;
    cross_riders?: number;
    merged_cross_days?: number;
    orders?: number;
    distance_matched?: number;
    walmart_subsidy_rows?: number;
    walmart_subsidy_fraud_excluded?: number;
    walmart_subsidy_stores?: number;
    walmart_subsidy_riders?: number;
    dapeng_subsidy_rows?: number;
    dapeng_subsidy_fraud_excluded?: number;
    dapeng_subsidy_riders?: number;
    ningbo_brand_totals?: Record<string, number>;
    dongguan_rtmart_rows?: number;
    dongguan_rtmart_ge4_rows?: number;
    dongguan_rider_stats_rows?: number;
    parttime_paid_rows?: number;
    parttime_paid_batches?: number;
    tianjin_distance_subsidy_rows?: number;
    tianjin_rtmart_att_rows?: number;
    separation_price_diff_rows?: number;
    abnormal_latest_date_n?: string;
    abnormal_counts?: {
      normal?: number;
      abnormal_with_exit?: number;
      abnormal_no_exit?: number;
      with_remark?: number;
    };
    written_sheets?: Record<string, number>;
  } | null;
  audit_backups_pending?: boolean;
  audit_backup_current?: string;
  audit_backup_items?: Array<{
    key?: string;
    label?: string;
    filename?: string;
    status?: 'pending' | 'running' | 'done' | 'error';
    total_rows?: number | null;
    elapsed_seconds?: number | null;
    detail?: string;
  }>;
  audit_backups?: Array<{
    key?: string;
    filename?: string;
    path?: string;
    total_rows?: number;
    files?: string[];
  }> | Record<string, unknown>;
  output_dir?: string;
  output_file?: string;
  output_filename?: string;
  logs?: Array<{ time: string; level: string; text: string }>;
}

interface FulltimePayrollWorkbenchProps {
  apiFetch: (url: string, init?: RequestInit) => Promise<Response>;
  active?: boolean;
}

const DATASET_CN: Record<string, string> = {
  rider_monthly: '风神账单',
  delivery_fee: '配送费',
  fraud: '欺诈单',
  delivery_waybill: '运单数据（全城送）',
  penalty: '违规扣款',
  problem: '问题单',
  rider_detail: '当月骑手详情',
  rider_detail_prev: '上月骑手详情',
  rider_detail_next: '次月骑手详情',
  attendance_detail: '骑手出勤',
  payment_binding: '骑手支付绑定',
  invitation_records: '线上拉新',
  material_rental: '物资租用登记',
  lcmdr_archive: '蓝橙骑手档案',
  lcmdr_exit: '蓝橙骑手离职',
  lcmdr_batch_exit: '蓝橙批量离职',
  lcmdr_exit_report: '蓝橙离职报备',
  lcmdr_part_price: '蓝橙兼职价格档案',
  lcmdr_leave: '蓝橙骑手请假',
  lcmdr_type_change: '蓝橙兼全职变更',
  lcmdr_rider_archive: '蓝橙骑手档案',
  lcmdr_resign_leave: '蓝橙离职请假',
  lcmdr_employment_change: '蓝橙兼全职变更',
};

const LIVE_REFRESH_OPTIONS: Array<{ key: string; label: string; desc: string }> = [
  { key: 'rider_monthly', label: '风神骑手账单', desc: '刷新当月账单并更新 MMDD 后缀与公式引用' },
  { key: 'payment_binding', label: '骑手支付绑定', desc: '刷新收款银行卡/绑定信息并更新 MMDD 后缀' },
  { key: 'rider_detail_next', label: '骑手详情（次月）', desc: '刷新次月跑单详情并同步重算 N-3 是否异常' },
  { key: 'lcmdr_exit_live', label: '蓝橙离职流程', desc: '刷新档案/骑手离职/批量离职/离职报备并更新离职备注' },
];

async function fileToBase64(file: File): Promise<string> {
  const buf = await file.arrayBuffer();
  const bytes = new Uint8Array(buf);
  let binary = '';
  for (let i = 0; i < bytes.length; i += 0x8000) {
    binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  }
  return btoa(binary);
}

function formatDateTime(iso?: string | null): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '—';
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function formatDuration(sec?: number | null): string {
  if (sec == null || !Number.isFinite(sec)) return '—';
  if (sec < 1) return sec <= 0 ? '<1秒' : `${sec.toFixed(1)}秒`;
  const s = Math.round(sec);
  if (s < 60) return `${s}秒`;
  const m = Math.floor(s / 60);
  const rem = s % 60;
  if (m < 60) return rem > 0 ? `${m}分${rem}秒` : `${m}分`;
  const h = Math.floor(m / 60);
  return `${h}时${m % 60}分`;
}

function shortTaskCode(id: string): string {
  return id.replace(/^ft_/i, '').slice(0, 6).toUpperCase();
}

function isTaskRunning(task: FulltimeTaskItem): boolean {
  return task.status === 'queued' || task.status === 'preparing' || task.status === 'calculating';
}

function statusMeta(status: FulltimeTaskItem['status']): { label: string; cls: string } {
  switch (status) {
    case 'completed':
      return { label: '已完成', cls: 'bg-emerald-50 text-emerald-700 border-emerald-200' };
    case 'preparing':
      return { label: '齐套资料中', cls: 'bg-sky-50 text-sky-700 border-sky-200' };
    case 'calculating':
      return { label: '核算生成中', cls: 'bg-indigo-50 text-indigo-700 border-indigo-200' };
    case 'queued':
      return { label: '排队中', cls: 'bg-amber-50 text-amber-700 border-amber-200' };
    case 'interrupted':
      return { label: '已中断', cls: 'bg-amber-50 text-amber-700 border-amber-200' };
    default:
      return { label: '异常', cls: 'bg-rose-50 text-rose-700 border-rose-200' };
  }
}

function materialStatusMeta(status: FulltimeMaterialItem['status']): { label: string; cls: string } {
  switch (status) {
    case 'ready':
      return { label: '已就绪', cls: 'bg-emerald-50 text-emerald-700 border-emerald-200' };
    case 'running':
      return { label: '拉取中', cls: 'bg-sky-50 text-sky-700 border-sky-200' };
    case 'skipped':
      return { label: '已跳过', cls: 'bg-slate-50 text-slate-500 border-slate-200' };
    case 'error':
      return { label: '异常', cls: 'bg-rose-50 text-rose-700 border-rose-200' };
    default:
      return { label: '等待中', cls: 'bg-amber-50 text-amber-700 border-amber-200' };
  }
}

export function FulltimePayrollWorkbench({ apiFetch, active = true }: FulltimePayrollWorkbenchProps) {
  const apiRef = useRef(apiFetch);
  apiRef.current = apiFetch;

  const recentMonths = useMemo(() => buildRecentMonths(todayShanghai(), 12), []);
  const [selectedMonth, setSelectedMonth] = useState<string>(() => recentMonths[1] || recentMonths[0] || '');
  const [selectedCities, setSelectedCities] = useState<string[]>([]);
  const [excludeSeparation, setExcludeSeparation] = useState(true);
  const [skipPaymentBinding, setSkipPaymentBinding] = useState(true);
  const [useCache, setUseCache] = useState(false);

  const [templates, setTemplates] = useState<FulltimeTemplateItem[]>([]);
  const [tasks, setTasks] = useState<FulltimeTaskItem[]>([]);
  const [hiddenCount, setHiddenCount] = useState(0);
  const [showTrash, setShowTrash] = useState(false);
  const [checkedIds, setCheckedIds] = useState<string[]>([]);

  const [loading, setLoading] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [statusFilter, setStatusFilter] = useState<'all' | 'running' | 'completed' | 'error'>('all');
  const [searchQuery, setSearchQuery] = useState('');
  const [cityFilter, setCityFilter] = useState('all');
  const [toast, setToast] = useState<{ text: string; tone: 'success' | 'error' | 'info' } | null>(null);

  const [detailTask, setDetailTask] = useState<FulltimeTaskItem | null>(null);
  const [detailTab, setDetailTab] = useState<'activity' | 'review' | 'live-refresh' | 'exclude'>('activity');
  const [copiedId, setCopiedId] = useState(false);
  const [copiedLogs, setCopiedLogs] = useState(false);
  const [excluding, setExcluding] = useState(false);
  const [inlineExcludeStates, setInlineExcludeStates] = useState<Record<string, 'running' | 'done' | 'error'>>({});
  const excludeFileRef = useRef<HTMLInputElement | null>(null);
  const inlineExcludeInputRef = useRef<HTMLInputElement | null>(null);
  const pendingExcludeTaskRef = useRef<FulltimeTaskItem | null>(null);

  const [deleteTargets, setDeleteTargets] = useState<FulltimeTaskItem[]>([]);
  const [deleteFilesFlag, setDeleteFilesFlag] = useState(true);

  const [templateModalOpen, setTemplateModalOpen] = useState(false);
  const [uploadCity, setUploadCity] = useState('');
  const [uploadingTpl, setUploadingTpl] = useState(false);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  // 二期：薪资方案导入 / 队列一键实时刷新 / 上传本地表实时刷新
  const [planImportTask, setPlanImportTask] = useState<FulltimeTaskItem | null>(null);
  const [importingPlan, setImportingPlan] = useState(false);
  const planFileInputRef = useRef<HTMLInputElement | null>(null);

  const [liveRefreshTargets, setLiveRefreshTargets] = useState<string[]>(() => LIVE_REFRESH_OPTIONS.map(o => o.key));
  const [refreshingLive, setRefreshingLive] = useState(false);
  const [liveClockNow, setLiveClockNow] = useState(() => Date.now());

  const [uploadRefreshOpen, setUploadRefreshOpen] = useState(false);
  const [uploadRefreshCity, setUploadRefreshCity] = useState('');
  const [uploadRefreshMonth, setUploadRefreshMonth] = useState('');
  const [uploadRefreshFile, setUploadRefreshFile] = useState<File | null>(null);
  const [uploadRefreshTargets, setUploadRefreshTargets] = useState<string[]>(() => LIVE_REFRESH_OPTIONS.map(o => o.key));
  const [uploadingRefresh, setUploadingRefresh] = useState(false);
  const uploadRefreshFileRef = useRef<HTMLInputElement | null>(null);

  const stationDir = useStationDirectory('fengshen', apiFetch, active);

  const showToast = useCallback((text: string, tone: 'success' | 'error' | 'info' = 'success') => {
    setToast({ text, tone });
  }, []);

  useEffect(() => {
    if (!toast) return;
    const t = setTimeout(() => setToast(null), 3800);
    return () => clearTimeout(t);
  }, [toast]);

  const loadTemplates = useCallback(async () => {
    try {
      const res = await apiRef.current('/api/fulltime/templates', { cache: 'no-store' });
      if (!res.ok) return;
      const data = await res.json();
      setTemplates(Array.isArray(data.templates) ? data.templates : []);
    } catch {
      // ignore transient error
    }
  }, []);

  const prevStatusMapRef = useRef<Map<string, string>>(new Map());

  const loadTasks = useCallback(async (silent = false, trashMode = showTrash) => {
    if (!silent) setLoading(true);
    try {
      const res = await apiRef.current(`/api/fulltime/queue?hidden=${trashMode ? 1 : 0}`, { cache: 'no-store' });
      if (!res.ok) return;
      const data = await res.json();
      const list: FulltimeTaskItem[] = Array.isArray(data.tasks) ? data.tasks : [];

      if (!trashMode) {
        const prevMap = prevStatusMapRef.current;
        if (prevMap.size > 0) {
          for (const t of list) {
            const oldStatus = prevMap.get(t.id);
            const wasActive = oldStatus === 'queued' || oldStatus === 'preparing' || oldStatus === 'calculating';
            if (wasActive && (t.status === 'completed' || t.status === 'error')) {
              const ok = t.status === 'completed';
              const title = `${t.city} ${t.month} 全职核算${ok ? '已完成' : '失败'}`;
              const dur = formatDuration(t.timing?.total_seconds);
              const subtitle = ok
                ? `${t.output_filename || '工资表已生成'}${dur !== '—' ? ` · 耗时 ${dur}` : ''}`
                : (t.current_action || '请点击任务查看详细日志');
              window.dispatchEvent(
                new CustomEvent('workbench:task-alert', {
                  detail: {
                    key: `fulltime:${t.id}:${t.status}:${Date.now()}`,
                    taskId: t.id,
                    kind: ok ? 'completed' : 'blocked',
                    title,
                    subtitle,
                    status: t.status,
                    canOpenDir: ok && Boolean(t.output_dir),
                    createdAt: Date.now(),
                  },
                }),
              );
              showToast(`${title}${ok ? '' : `：${subtitle}`}`, ok ? 'success' : 'error');
            }
          }
        }
        const nextMap = new Map<string, string>();
        for (const t of list) nextMap.set(t.id, t.status);
        prevStatusMapRef.current = nextMap;
      }

      setTasks(list);
      setHiddenCount(Number(data.hidden_count || 0));
      setDetailTask(prev => (prev ? list.find(t => t.id === prev.id) || prev : null));
    } finally {
      if (!silent) setLoading(false);
    }
  }, [showTrash, showToast]);

  useEffect(() => {
    if (!active) return;
    void loadTemplates();
    void loadTasks(false, showTrash);
  }, [active, showTrash, loadTemplates, loadTasks]);

  const hasRunningLiveRefresh = useMemo(
    () => tasks.some(t => (t.live_refresh_runs || []).some(r => r.status === 'running')),
    [tasks],
  );
  const hasRunning = useMemo(
    () => tasks.some(t => isTaskRunning(t) || Boolean(t.audit_backups_pending)) || hasRunningLiveRefresh,
    [tasks, hasRunningLiveRefresh],
  );
  useEffect(() => {
    if (!active || !hasRunning || showTrash) return;
    const timer = setInterval(() => void loadTasks(true, false), 1000);
    return () => clearInterval(timer);
  }, [active, hasRunning, showTrash, loadTasks]);

  useEffect(() => {
    if (!detailTask || detailTab !== 'live-refresh') return;
    const running = (detailTask.live_refresh_runs || []).some(r => r.status === 'running');
    if (!running) return;
    setLiveClockNow(Date.now());
    const t = setInterval(() => setLiveClockNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, [detailTask, detailTab]);

  const templateMap = useMemo(() => {
    const map = new Map<string, FulltimeTemplateItem>();
    for (const tpl of templates) {
      if (tpl.available) map.set(tpl.city, tpl);
    }
    return map;
  }, [templates]);

  const cityList = useMemo(() => {
    const set = new Set<string>();
    const ordered: string[] = [];
    for (const tpl of templates) {
      if (tpl.available && !set.has(tpl.city)) {
        set.add(tpl.city);
        ordered.push(tpl.city);
      }
    }
    for (const c of stationDir.data?.cities || []) {
      const name = String(c?.name || '').trim();
      if (name && !set.has(name)) {
        set.add(name);
        ordered.push(name);
      }
    }
    return ordered;
  }, [templates, stationDir.data?.cities]);

  const readyCities = useMemo(() => cityList.filter(c => templateMap.has(c)), [cityList, templateMap]);

  const toggleCity = (city: string) => {
    if (!templateMap.has(city)) return;
    setSelectedCities(prev => (prev.includes(city) ? prev.filter(c => c !== city) : [...prev, city]));
  };

  const handleSubmit = async () => {
    if (!selectedCities.length) {
      showToast('请先选择至少一个已配置全职模板的城市', 'error');
      return;
    }
    if (!selectedMonth) {
      showToast('请选择结算月份', 'error');
      return;
    }
    setSubmitting(true);
    try {
      const res = await apiRef.current('/api/fulltime/queue/submit', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          cities: selectedCities,
          month: selectedMonth,
          exclude_separation: excludeSeparation,
          skip_payment_binding: skipPaymentBinding,
          use_cache: false,
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '提交全职核算任务失败');
      showToast(`已提交 ${selectedCities.length} 个城市的全职核算任务（${selectedMonth}）`, 'success');
      setSelectedCities([]);
      if (showTrash) setShowTrash(false);
      await loadTasks(true, false);
    } catch (err) {
      showToast(err instanceof Error ? err.message : '提交失败', 'error');
    } finally {
      setSubmitting(false);
    }
  };

  const handleStop = async (taskId: string) => {
    try {
      const res = await apiRef.current(`/api/fulltime/queue/${encodeURIComponent(taskId)}/stop`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: '{}',
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || '暂停失败');
      showToast('已暂停/停止该全职核算任务', 'success');
      await loadTasks(true);
    } catch (err) {
      showToast(err instanceof Error ? err.message : '暂停失败', 'error');
    }
  };

  const handleRetry = async (taskId: string) => {
    try {
      const res = await apiRef.current(`/api/fulltime/queue/${encodeURIComponent(taskId)}/retry`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: '{}',
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || '重试失败');
      showToast('已重新加入全职核算队列', 'success');
      await loadTasks(true);
    } catch (err) {
      showToast(err instanceof Error ? err.message : '重试失败', 'error');
    }
  };

  const handleVisibility = async (ids: string[], restore: boolean) => {
    if (!ids.length) return;
    try {
      const res = await apiRef.current('/api/fulltime/queue/visibility', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ids, restore }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || '操作失败');
      setCheckedIds(prev => prev.filter(id => !ids.includes(id)));
      if (detailTask && ids.includes(detailTask.id)) setDetailTask(null);
      showToast(restore ? `已恢复 ${ids.length} 条全职任务` : `已移入回收站（${ids.length} 条）`, 'success');
      await loadTasks(true);
    } catch (err) {
      showToast(err instanceof Error ? err.message : '操作失败', 'error');
    }
  };

  const confirmPermanentDelete = async () => {
    const ids = deleteTargets.map(t => t.id);
    if (!ids.length) return;
    try {
      const res = await apiRef.current('/api/fulltime/queue/permanent-delete', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ids, delete_files: deleteFilesFlag }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || '彻底删除失败');
      setDeleteTargets([]);
      setCheckedIds(prev => prev.filter(id => !ids.includes(id)));
      if (detailTask && ids.includes(detailTask.id)) setDetailTask(null);
      showToast(`已彻底删除 ${ids.length} 条全职任务`, 'success');
      await loadTasks(true);
    } catch (err) {
      showToast(err instanceof Error ? err.message : '彻底删除失败', 'error');
    }
  };

  const handleOpenDir = async (task: FulltimeTaskItem) => {
    try {
      const res = await apiRef.current(`/api/fulltime/queue/${encodeURIComponent(task.id)}/open-dir`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: '{}',
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || '结果目录尚未生成');
      if (data.opened) {
        showToast('已打开本地结果目录', 'success');
      } else if (data.path) {
        const ok = await copyTextToClipboard(data.path);
        showToast(ok ? `已复制结果目录路径：${data.path}` : `结果目录：${data.path}`, 'info');
      }
    } catch (err) {
      showToast(err instanceof Error ? err.message : '无法打开目录', 'error');
    }
  };

  const handleDownload = async (task: FulltimeTaskItem) => {
    try {
      const res = await apiRef.current(`/api/fulltime/queue/${encodeURIComponent(task.id)}/download`);
      if (!res.ok) throw new Error('下载失败，文件可能已移除');
      const blob = await res.blob();
      saveDownloadBlob(blob, task.output_filename || `${task.city}_${task.month}_全职薪资表.xlsx`);
    } catch (err) {
      showToast(err instanceof Error ? err.message : '下载失败', 'error');
    }
  };

  const handleDownloadRoster = async (task: FulltimeTaskItem) => {
    try {
      const res = await apiRef.current(`/api/fulltime/queue/${encodeURIComponent(task.id)}/roster-export`);
      if (!res.ok) {
        const d = await res.json().catch(() => ({}));
        throw new Error(d.detail || '未找到该批次的发薪名单文件');
      }
      const blob = await res.blob();
      saveDownloadBlob(blob, task.roster_export_filename || `${task.month}_${task.city}发薪名单与方案判定.xlsx`);
      showToast(`已下载「${task.city}」5 表发薪名单`, 'success');
    } catch (err) {
      showToast(err instanceof Error ? err.message : '导出发薪名单失败', 'error');
    }
  };

  const handleImportSalaryPlan = async (task: FulltimeTaskItem, file: File) => {
    setImportingPlan(true);
    try {
      const b64 = await fileToBase64(file);
      const res = await apiRef.current(`/api/fulltime/queue/${encodeURIComponent(task.id)}/import-salary-plan`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ filename: file.name, file_base64: b64 }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || '导入薪资方案失败');
      showToast(data.message || '薪资方案已原位回填', 'success');
      if (data.task && detailTask?.id === task.id) setDetailTask(data.task);
      await loadTasks(true);
    } catch (err) {
      showToast(err instanceof Error ? err.message : '导入薪资方案失败', 'error');
    } finally {
      setImportingPlan(false);
      setPlanImportTask(null);
      if (planFileInputRef.current) planFileInputRef.current.value = '';
    }
  };

  const handleStartLiveRefresh = async (targetTask: FulltimeTaskItem) => {
    if (!liveRefreshTargets.length) {
      showToast('请至少勾选 1 项需要刷新的实时数据', 'error');
      return;
    }
    setRefreshingLive(true);
    try {
      const res = await apiRef.current(`/api/fulltime/queue/${encodeURIComponent(targetTask.id)}/refresh-live`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ targets: liveRefreshTargets }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || '启动实时数据刷新失败');
      showToast(data.message || '已启动后台实时数据刷新', 'info');
      if (data.task && detailTask?.id === targetTask.id) {
        setDetailTask(data.task);
      }
      await loadTasks(true);
    } catch (err) {
      showToast(err instanceof Error ? err.message : '启动实时数据刷新失败', 'error');
    } finally {
      setRefreshingLive(false);
    }
  };

  const handleConfirmUploadLiveRefresh = async () => {
    const targetCity = uploadRefreshCity.trim();
    const targetMonth = uploadRefreshMonth.trim() || selectedMonth;
    if (!targetCity) {
      showToast('请选择工资表对应的城市', 'error');
      return;
    }
    if (!targetMonth) {
      showToast('请选择结算月份', 'error');
      return;
    }
    if (!uploadRefreshFile) {
      showToast('请先选择需要刷新的本地全职工资表（.xlsx）', 'error');
      return;
    }
    if (!uploadRefreshTargets.length) {
      showToast('请至少勾选 1 项需要刷新的实时数据', 'error');
      return;
    }
    setUploadingRefresh(true);
    try {
      const b64 = await fileToBase64(uploadRefreshFile);
      const res = await apiRef.current('/api/fulltime/refresh-live-upload', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          city: targetCity,
          month: targetMonth,
          filename: uploadRefreshFile.name,
          file_base64: b64,
          targets: uploadRefreshTargets,
          exclude_separation: excludeSeparation,
        }),
      });
      if (!res.ok) {
        const d = await res.json().catch(() => ({}));
        throw new Error(d.detail || '上传表实时刷新失败');
      }
      const blob = await res.blob();
      const summaryHdr = res.headers.get('X-Refresh-Summary');
      const summaryText = summaryHdr ? decodeURIComponent(summaryHdr) : '本地表实时数据刷新完成，已开始下载';
      const stem = uploadRefreshFile.name.replace(/\.xlsx$/i, '');
      saveDownloadBlob(blob, `${stem}_已刷新.xlsx`);
      showToast(summaryText, 'success');
      setUploadRefreshOpen(false);
      setUploadRefreshFile(null);
      if (uploadRefreshFileRef.current) uploadRefreshFileRef.current.value = '';
    } catch (err) {
      showToast(err instanceof Error ? err.message : '上传表实时刷新失败', 'error');
    } finally {
      setUploadingRefresh(false);
    }
  };

  const handleBatchDownload = async (targetTasks: FulltimeTaskItem[]) => {
    const completedIds = targetTasks.filter(t => t.status === 'completed').map(t => t.id);
    if (!completedIds.length) {
      showToast('没有可下载的已完成全职任务', 'error');
      return;
    }
    try {
      const res = await apiRef.current('/api/fulltime/queue/batch-download', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ids: completedIds }),
      });
      if (!res.ok) {
        const d = await res.json().catch(() => ({}));
        throw new Error(d.detail || '批量下载失败');
      }
      const blob = await res.blob();
      const fname =
        completedIds.length === 1
          ? targetTasks.find(t => t.id === completedIds[0])?.output_filename || '全职薪资表.xlsx'
          : `全职薪资表批量打包_${completedIds.length}份.zip`;
      saveDownloadBlob(blob, fname);
      showToast(`已开始下载 ${completedIds.length} 份全职工资表`, 'success');
    } catch (err) {
      showToast(err instanceof Error ? err.message : '批量下载失败', 'error');
    }
  };

  const handleDownloadMaterial = async (task: FulltimeTaskItem, mat: FulltimeMaterialItem) => {
    try {
      const res = await apiRef.current(
        `/api/fulltime/queue/${encodeURIComponent(task.id)}/materials/${encodeURIComponent(mat.key)}/download`,
      );
      if (!res.ok) {
        const d = await res.json().catch(() => ({}));
        throw new Error(d.detail || '原始资料文件不可用');
      }
      const blob = await res.blob();
      saveDownloadBlob(blob, mat.filename?.split('、')[0] || `${task.city}_${mat.label}.xlsx`);
    } catch (err) {
      showToast(err instanceof Error ? err.message : '下载原始资料失败', 'error');
    }
  };

  const handleDownloadAllMaterials = async (task: FulltimeTaskItem) => {
    try {
      showToast('正在打包已就绪的原始资料...', 'success');
      const res = await apiRef.current(
        `/api/fulltime/queue/${encodeURIComponent(task.id)}/materials/download-all`,
      );
      if (!res.ok) {
        const d = await res.json().catch(() => ({}));
        throw new Error(d.detail || '当前暂无可打包的原始资料');
      }
      const blob = await res.blob();
      saveDownloadBlob(blob, `${task.city}_${task.month}_全职原始资料包.zip`);
      showToast('原始资料打包下载已开始', 'success');
    } catch (err) {
      showToast(err instanceof Error ? err.message : '打包下载资料失败', 'error');
    }
  };

  const handleOpenMaterialsDir = async (task: FulltimeTaskItem) => {
    try {
      const res = await apiRef.current(
        `/api/fulltime/queue/${encodeURIComponent(task.id)}/materials/open-dir`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({}),
        },
      );
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || '无法打开资料目录');
      if (data.opened) {
        showToast('已打开资料目录', 'success');
      } else if (data.path) {
        await copyTextToClipboard(data.path);
        showToast(`已复制资料目录路径：${data.path}`, 'success');
      }
    } catch (err) {
      showToast(err instanceof Error ? err.message : '打开目录失败', 'error');
    }
  };

  const handleExcludeProblems = async (task: FulltimeTaskItem, file: File) => {
    setExcluding(true);
    setInlineExcludeStates(prev => ({ ...prev, [task.id]: 'running' }));
    setDetailTask(task);
    setDetailTab('exclude');
    try {
      const buf = await file.arrayBuffer();
      const bytes = new Uint8Array(buf);
      let binary = '';
      for (let i = 0; i < bytes.length; i += 0x8000) {
        binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
      }
      const res = await apiRef.current(`/api/fulltime/queue/${encodeURIComponent(task.id)}/exclude-problem-orders`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ filename: file.name, file_base64: btoa(binary) }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || '问题单剔除失败');
      const okMsg = data.message || '问题单剔除完成';
      setInlineExcludeStates(prev => ({ ...prev, [task.id]: 'done' }));
      showToast(okMsg, 'success');
      window.dispatchEvent(
        new CustomEvent('workbench:task-alert', {
          detail: {
            key: `fulltime:exclude:${task.id}:${Date.now()}`,
            taskId: task.id,
            kind: 'completed',
            title: `${task.city} ${task.month} 问题单剔除已完成`,
            subtitle: okMsg,
            status: 'completed',
            canOpenDir: Boolean(task.output_dir),
            createdAt: Date.now(),
          },
        }),
      );
      if (data.task) setDetailTask(data.task);
      await loadTasks(true);
    } catch (err) {
      const errMsg = err instanceof Error ? err.message : '问题单剔除失败';
      setInlineExcludeStates(prev => ({ ...prev, [task.id]: 'error' }));
      showToast(errMsg, 'error');
      window.dispatchEvent(
        new CustomEvent('workbench:task-alert', {
          detail: {
            key: `fulltime:exclude:${task.id}:${Date.now()}`,
            taskId: task.id,
            kind: 'blocked',
            title: `${task.city} ${task.month} 问题单剔除失败`,
            subtitle: errMsg,
            status: 'error',
            canOpenDir: false,
            createdAt: Date.now(),
          },
        }),
      );
    } finally {
      setExcluding(false);
      if (excludeFileRef.current) excludeFileRef.current.value = '';
      if (inlineExcludeInputRef.current) inlineExcludeInputRef.current.value = '';
    }
  };

  const handleUploadTemplate = async (file: File) => {
    const targetCity = uploadCity.trim() || file.name.replace(/-全职template\.xlsx$|-template\.xlsx$|\.xlsx$/i, '').trim();
    if (!targetCity) {
      showToast('请先输入该全职模板对应的城市名称', 'error');
      return;
    }
    setUploadingTpl(true);
    try {
      const buf = await file.arrayBuffer();
      const bytes = new Uint8Array(buf);
      let binary = '';
      for (let i = 0; i < bytes.length; i += 0x8000) {
        binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
      }
      const res = await apiRef.current('/api/fulltime/templates', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ city: targetCity, file_base64: btoa(binary) }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || '上传全职模板失败');
      showToast(`已保存「${targetCity}」全职模板`, 'success');
      setUploadCity('');
      await loadTemplates();
    } catch (err) {
      showToast(err instanceof Error ? err.message : '上传失败', 'error');
    } finally {
      setUploadingTpl(false);
      if (fileInputRef.current) fileInputRef.current.value = '';
    }
  };

  const handleDeleteTemplate = async (filename: string) => {
    try {
      const res = await apiRef.current(`/api/fulltime/templates/${encodeURIComponent(filename)}`, { method: 'DELETE' });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || '删除模板失败');
      showToast(`已删除全职模板 ${filename}`, 'success');
      await loadTemplates();
    } catch (err) {
      showToast(err instanceof Error ? err.message : '删除失败', 'error');
    }
  };

  const taskCities = useMemo(() => Array.from(new Set(tasks.map(t => t.city).filter(Boolean))), [tasks]);
  const completedTasks = useMemo(() => tasks.filter(t => t.status === 'completed'), [tasks]);

  const filteredTasks = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return tasks.filter(t => {
      if (statusFilter === 'running' && !isTaskRunning(t)) return false;
      if (statusFilter === 'completed' && t.status !== 'completed') return false;
      if (statusFilter === 'error' && t.status !== 'error' && t.status !== 'interrupted') return false;
      if (cityFilter !== 'all' && t.city !== cityFilter) return false;
      if (q) {
        const hay = `${t.city} ${t.month} ${t.template} ${shortTaskCode(t.id)}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }, [tasks, statusFilter, cityFilter, searchQuery]);

  const allChecked = filteredTasks.length > 0 && filteredTasks.every(t => checkedIds.includes(t.id));
  const chosenTasks = useMemo(() => tasks.filter(t => checkedIds.includes(t.id)), [tasks, checkedIds]);

  return (
    <div className="w-full space-y-4 pb-6">
      {toast && createPortal(
        <div
          className={`fixed top-16 right-6 z-[1100] px-4 py-2.5 rounded-xl border shadow-lg text-xs font-medium flex items-center gap-2 ${
            toast.tone === 'error'
              ? 'bg-rose-50 border-rose-200 text-rose-700'
              : toast.tone === 'info'
                ? 'bg-sky-50 border-sky-200 text-sky-700'
                : 'bg-emerald-50 border-emerald-200 text-emerald-700'
          }`}
        >
          {toast.tone === 'error' ? <AlertCircle size={14} /> : <CheckCircle2 size={14} />}
          <span>{toast.text}</span>
        </div>,
        document.body,
      )}

      {/* 顶部发起全职核算卡片（紧凑两行工具条布局） */}
      <section className="wbx-card overflow-hidden">
        {/* 第 1 行：标题 + 结算月份（近 3 月）+ 选项开关 + 右侧操作按钮 */}
        <div className="px-4 py-2.5 flex flex-wrap items-center justify-between gap-2.5 border-b border-[var(--wbx-border)]/75">
          <div className="flex flex-wrap items-center gap-3 min-w-0">
            <div className="flex items-center gap-2 shrink-0">
              <span className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-lg bg-[var(--wbx-primary-soft)] text-[var(--wbx-primary)] border border-[var(--wbx-primary-border)]/50">
                <Users size={14.5} />
              </span>
              <h2 className="text-[14px] font-semibold text-[var(--wbx-text)] leading-none">
                全职薪资自动核算
              </h2>
            </div>

            <span className="hidden sm:inline-block h-4 w-px bg-[var(--wbx-border)]" aria-hidden="true" />

            {/* 结算月份：仅显示近 2 个月分段按钮 */}
            <div className="inline-flex items-center gap-1.5">
              <span className="text-[12px] text-[var(--wbx-text-muted)] shrink-0">结算月份</span>
              <div className="inline-flex items-center p-0.5 rounded-lg bg-[var(--wbx-surface-subtle)] border border-[var(--wbx-border)]/80">
                {recentMonths.slice(0, 2).map(m => (
                  <button
                    key={m}
                    type="button"
                    onClick={() => setSelectedMonth(m)}
                    className={`h-6.5 px-2.5 rounded-md text-[12px] tabular-nums transition ${
                      selectedMonth === m
                        ? 'bg-[var(--wbx-surface)] text-[var(--wbx-primary)] font-semibold shadow-2xs ring-1 ring-[var(--wbx-primary-border)]/60'
                        : 'text-[var(--wbx-text-secondary)] hover:text-[var(--wbx-text)]'
                    }`}
                  >
                    {m}
                  </button>
                ))}
              </div>
            </div>

            <span className="hidden md:inline-block h-4 w-px bg-[var(--wbx-border)]" aria-hidden="true" />

            <div className="flex items-center gap-3">
              <label className="inline-flex items-center gap-1.5 text-[12px] text-[var(--wbx-text-secondary)] cursor-pointer select-none">
                <input
                  type="checkbox"
                  checked={excludeSeparation}
                  onChange={e => setExcludeSeparation(e.target.checked)}
                  className="accent-[var(--wbx-primary)] h-3.5 w-3.5"
                />
                <span>排除取分离</span>
              </label>
              <label
                className="inline-flex items-center gap-1.5 text-[12px] text-[var(--wbx-text-secondary)] cursor-pointer select-none"
                title="勾选后跳过骑手支付绑定（无需商翼认证）"
              >
                <input
                  type="checkbox"
                  checked={skipPaymentBinding}
                  onChange={e => setSkipPaymentBinding(e.target.checked)}
                  className="accent-[var(--wbx-primary)] h-3.5 w-3.5"
                />
                <span>跳过支付绑定</span>
              </label>
            </div>
          </div>

          <div className="flex items-center gap-2 shrink-0">
            <button
              type="button"
              onClick={() => {
                setUploadRefreshCity(readyCities[0] || '');
                setUploadRefreshMonth(selectedMonth);
                setUploadRefreshFile(null);
                setUploadRefreshTargets(LIVE_REFRESH_OPTIONS.map(o => o.key));
                setUploadRefreshOpen(true);
              }}
              className="h-7.5 px-2.5 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface)] hover:bg-[var(--wbx-surface-subtle)] text-[12px] font-medium text-[var(--wbx-text-secondary)] inline-flex items-center gap-1.5 transition"
              title="上传本地已手工编辑的全职工资表，仅刷新实时底表与蓝橙离职备注"
            >
              <RefreshCw size={12.5} />
              <span>上传表刷新</span>
            </button>
            <button
              type="button"
              onClick={() => setTemplateModalOpen(true)}
              className="h-7.5 px-2.5 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface)] hover:bg-[var(--wbx-surface-subtle)] text-[12px] font-medium text-[var(--wbx-text-secondary)] inline-flex items-center gap-1.5 transition"
            >
              <FileSpreadsheet size={13} />
              <span>全职模板</span>
              <span className="px-1.5 rounded-full text-[11px] bg-[var(--wbx-surface-subtle)] text-[var(--wbx-text-muted)] tabular-nums">
                {readyCities.length}
              </span>
            </button>
            <button
              type="button"
              disabled={submitting || !selectedCities.length}
              onClick={handleSubmit}
              className="h-7.5 px-3.5 rounded-lg bg-[var(--wbx-primary)] hover:opacity-95 disabled:opacity-45 text-white text-[12px] font-medium inline-flex items-center gap-1.5 shadow-xs transition"
            >
              {submitting ? <Loader2 size={13} className="animate-spin" /> : <Play size={13} />}
              <span>开始全职核算{selectedCities.length ? `（${selectedCities.length}城）` : ''}</span>
            </button>
          </div>
        </div>

        {/* 第 2 行：核算城市横向胶囊单行排布 + 右侧全选 */}
        <div className="px-4 py-2 bg-[var(--wbx-surface-subtle)]/35 flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-1.5 min-w-0">
            <span className="text-[12px] text-[var(--wbx-text-muted)] mr-1 shrink-0">
              核算城市
            </span>
            {cityList.map(city => {
              const tpl = templateMap.get(city);
              const selected = selectedCities.includes(city);
              return (
                <button
                  key={city}
                  type="button"
                  disabled={!tpl}
                  onClick={() => toggleCity(city)}
                  title={
                    tpl
                      ? `模板：${tpl.filename}`
                      : '该城市尚未配置全职模板，请点击右上角「全职模板」上传'
                  }
                  className={`h-7 px-2.5 rounded-md border text-[12px] inline-flex items-center gap-1 transition ${
                    !tpl
                      ? 'border-dashed border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)]/60 text-[var(--wbx-text-subtle)] opacity-55 cursor-not-allowed'
                      : selected
                        ? 'border-[var(--wbx-primary-border)] bg-[var(--wbx-primary-soft)] text-[var(--wbx-primary)] font-semibold shadow-2xs'
                        : 'border-[var(--wbx-border)] bg-[var(--wbx-surface)] text-[var(--wbx-text)] hover:border-[var(--wbx-border-strong)] hover:bg-[var(--wbx-surface-subtle)]/60'
                  }`}
                >
                  <span>{city}</span>
                  {!tpl && <span className="text-[10px]">未配</span>}
                </button>
              );
            })}
          </div>

          <div className="flex items-center gap-2.5 shrink-0">
            {selectedCities.length > 0 && (
              <span className="text-[11.5px] text-[var(--wbx-text-subtle)] tabular-nums">
                已选 {selectedCities.length}/{readyCities.length} 城
              </span>
            )}
            <button
              type="button"
              disabled={!readyCities.length}
              onClick={() =>
                setSelectedCities(selectedCities.length === readyCities.length ? [] : [...readyCities])
              }
              className="text-[12px] font-medium text-[var(--wbx-primary)] hover:underline disabled:opacity-40"
            >
              {selectedCities.length === readyCities.length && readyCities.length > 0 ? '清空选择' : '全选已配模板城市'}
            </button>
          </div>
        </div>
      </section>

      {/* 全职核算队列列表（1:1 复刻兼职操作栏、筛选、回收站与多选） */}
      <section className="wbx-card p-4 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2.5">
          <div className="flex items-center gap-2">
            <h3 className="text-[14.5px] font-semibold text-[var(--wbx-text)]">
              {showTrash ? '已移除的全职任务' : '全职核算队列'}
            </h3>
            <span className="text-xs px-2 py-0.5 rounded-full bg-[var(--wbx-surface-subtle)] text-[var(--wbx-text-muted)] tabular-nums">
              {tasks.length}
            </span>
          </div>

          <div className="flex items-center gap-2 flex-wrap">
            {!showTrash && (
              <button
                type="button"
                disabled={!completedTasks.length}
                onClick={() => void handleBatchDownload(completedTasks)}
                className="h-8 px-3 rounded-lg bg-[var(--wbx-primary)] text-white text-xs font-medium inline-flex items-center gap-1.5 disabled:opacity-40"
              >
                <Download size={13} />
                <span>下载已完成</span>
                <span className="px-1.5 py-0.2 rounded-full bg-white/20 text-[11px] tabular-nums">
                  {completedTasks.length}
                </span>
              </button>
            )}
            <button
              type="button"
              onClick={() => {
                setShowTrash(prev => !prev);
                setCheckedIds([]);
              }}
              className={`h-8 px-3 rounded-lg border text-xs font-medium inline-flex items-center gap-1.5 transition ${
                showTrash
                  ? 'border-[var(--wbx-primary-border)] bg-[var(--wbx-primary-soft)] text-[var(--wbx-primary)]'
                  : 'border-[var(--wbx-border)] bg-[var(--wbx-surface)] text-[var(--wbx-text-secondary)] hover:bg-[var(--wbx-surface-subtle)]'
              }`}
            >
              <Archive size={13} />
              <span>{showTrash ? '返回队列' : `已移除${hiddenCount > 0 ? ` (${hiddenCount})` : ''}`}</span>
            </button>
          </div>
        </div>

        {/* 状态筛选 + 搜索 + 城市筛选 */}
        <div className="flex flex-wrap items-center justify-between gap-2 pb-2 border-b border-[var(--wbx-border)]">
          <div className="flex items-center gap-1">
            {([
              ['all', `全部 ${tasks.length}`],
              ['running', `执行中 ${tasks.filter(isTaskRunning).length}`],
              ['completed', `已完成 ${completedTasks.length}`],
              ['error', `异常/中断 ${tasks.filter(t => t.status === 'error' || t.status === 'interrupted').length}`],
            ] as const).map(([key, label]) => (
              <button
                key={key}
                type="button"
                onClick={() => setStatusFilter(key)}
                className={`px-2.5 py-1 rounded-lg text-xs transition ${
                  statusFilter === key
                    ? 'bg-[var(--wbx-primary-soft)] text-[var(--wbx-primary)] font-semibold'
                    : 'text-[var(--wbx-text-muted)] hover:bg-[var(--wbx-surface-subtle)]'
                }`}
              >
                {label}
              </button>
            ))}
          </div>

          <div className="flex items-center gap-2">
            <div className="relative">
              <Search size={13} className="absolute left-2.5 top-1/2 -translate-y-1/2 text-[var(--wbx-text-subtle)]" />
              <input
                type="text"
                value={searchQuery}
                onChange={e => setSearchQuery(e.target.value)}
                placeholder="搜索城市、月份、编号..."
                className="h-7 pl-7 pr-2.5 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface)] text-xs w-44 focus:outline-none focus:border-[var(--wbx-primary)]"
              />
            </div>
            <select
              value={cityFilter}
              onChange={e => setCityFilter(e.target.value)}
              className="h-7 px-2 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface)] text-xs text-[var(--wbx-text-secondary)] focus:outline-none"
            >
              <option value="all">全部城市</option>
              {taskCities.map(c => (
                <option key={c} value={c}>{c}</option>
              ))}
            </select>
            <button
              type="button"
              onClick={() => void loadTasks(false, showTrash)}
              className="h-7 px-2.5 rounded-lg border border-[var(--wbx-border)] text-xs text-[var(--wbx-text-secondary)] hover:bg-[var(--wbx-surface-subtle)] inline-flex items-center gap-1"
            >
              <RefreshCw size={12} className={loading ? 'animate-spin' : ''} />
              <span>刷新</span>
            </button>
          </div>
        </div>

        {/* 勾选后的批量操作条 */}
        {chosenTasks.length > 0 && (
          <div className="flex items-center justify-between px-3 py-2 rounded-xl bg-[var(--wbx-primary-soft)]/70 border border-[var(--wbx-primary-border)] text-xs">
            <span className="font-medium text-[var(--wbx-primary)]">
              已选择 {chosenTasks.length} 条全职任务
            </span>
            <div className="flex items-center gap-2">
              {!showTrash && chosenTasks.some(t => t.status === 'completed') && (
                <button
                  type="button"
                  onClick={() => void handleBatchDownload(chosenTasks)}
                  className="h-7 px-2.5 rounded-md bg-[var(--wbx-primary)] text-white inline-flex items-center gap-1"
                >
                  <Download size={12} />
                  <span>批量下载</span>
                </button>
              )}
              <button
                type="button"
                onClick={() => void handleVisibility(chosenTasks.filter(t => !isTaskRunning(t)).map(t => t.id), showTrash)}
                className="h-7 px-2.5 rounded-md border border-[var(--wbx-border)] bg-[var(--wbx-surface)] text-[var(--wbx-text-secondary)] inline-flex items-center gap-1"
              >
                <Archive size={12} />
                <span>{showTrash ? '批量恢复' : '移入已移除'}</span>
              </button>
              <button
                type="button"
                onClick={() => {
                  const deletable = chosenTasks.filter(t => !isTaskRunning(t));
                  if (!deletable.length) {
                    showToast('执行中任务请先暂停后再彻底删除', 'error');
                    return;
                  }
                  setDeleteFilesFlag(true);
                  setDeleteTargets(deletable);
                }}
                className="h-7 px-2.5 rounded-md border border-rose-200 bg-rose-50 text-rose-700 inline-flex items-center gap-1"
              >
                <Trash2 size={12} />
                <span>彻底删除</span>
              </button>
            </div>
          </div>
        )}

        <div className="wbx-payroll__table-wrap">
          <table className="wbx-payroll__table">
            <thead>
              <tr>
                <th className="pq-check">
                  <input
                    type="checkbox"
                    checked={allChecked}
                    disabled={!filteredTasks.length}
                    onChange={() =>
                      setCheckedIds(allChecked ? [] : filteredTasks.map(t => t.id))
                    }
                  />
                </th>
                <th className="pq-col-approval">编号</th>
                <th className="pq-col-city">城市</th>
                <th className="pq-col-period">结算月份</th>
                <th className="pq-col-type">结算类型</th>
                <th className="pq-col-applicants">总单量</th>
                <th className="pq-col-applicants">人数</th>
                <th className="pq-col-generated">生成时间</th>
                <th className="pq-col-progress">核算进度</th>
                <th className="pq-col-ops">操作</th>
              </tr>
            </thead>
            <tbody>
              {filteredTasks.map(task => {
                const running = isTaskRunning(task);
                const checked = checkedIds.includes(task.id);
                const code = shortTaskCode(task.id);
                const totalOrders = resolveTaskTotalOrders(task);
                const toneInfo = fulltimeTone(task.status);
                const pct = Number.isFinite(task.progress) ? Math.max(0, Math.min(100, Math.round(task.progress))) : 0;
                const showProgressBar = running && task.status !== 'queued' && pct > 0;
                const popoverModel = buildFulltimePopoverModel(task);
                return (
                  <tr
                    key={task.id}
                    className={`pq-row${detailTask?.id === task.id ? ' is-detail-open' : ''}`}
                    onClick={() => {
                      setDetailTask(task);
                      setDetailTab('activity');
                    }}
                  >
                    <td className="pq-check" onClick={e => e.stopPropagation()}>
                      <input
                        type="checkbox"
                        checked={checked}
                        onChange={() =>
                          setCheckedIds(prev => (checked ? prev.filter(id => id !== task.id) : [...prev, task.id]))
                        }
                      />
                    </td>
                    <td className="pq-col-approval">
                      <span className="font-mono text-[12px] text-[var(--wbx-text-muted)]">{code}</span>
                    </td>
                    <td className="pq-col-city">
                      <span className="pq-city-text">{task.city}</span>
                    </td>
                    <td className="pq-col-period">
                      <span className="pq-period-inline tabular-nums">{task.month}</span>
                    </td>
                    <td className="pq-col-type">
                      <span className="pq-type-text is-fengshen">全职月结</span>
                    </td>
                    <td
                      className="pq-col-applicants tabular-nums"
                      title={totalOrders != null ? `精确总单量：${totalOrders.toLocaleString('zh-CN')}` : undefined}
                    >
                      {totalOrders != null ? (
                        <span className="pq-num-text">{formatOrderCountW(totalOrders)}</span>
                      ) : (
                        <span className="pq-empty-val">—</span>
                      )}
                    </td>
                    <td className="pq-col-applicants tabular-nums">
                      {task.stats?.riders != null ? (
                        <span className="pq-num-text">{task.stats.riders}</span>
                      ) : (
                        <span className="pq-empty-val">—</span>
                      )}
                    </td>
                    <td className="pq-col-generated tabular-nums">
                      <span className="pq-generated-text">
                        {formatDateTime(task.finished_at || task.created_at)}
                      </span>
                    </td>
                    <td className="pq-col-progress">
                      <div className="pq-progress-top">
                        <StatusHoverPopover model={popoverModel}>
                          <span
                            className={`wbx-pill ${toneClass(toneInfo.pill)}${showProgressBar ? ' wbx-pill--has-progress' : ''}`}
                            aria-label={showProgressBar ? `${toneInfo.label} ${pct}%` : toneInfo.label}
                          >
                            {showProgressBar && (
                              <span
                                className="wbx-pill__fill"
                                style={{ width: `${pct}%` }}
                                aria-hidden="true"
                              />
                            )}
                            <span className="wbx-pill__content">
                              <span className="wbx-pill__lead">
                                {running && task.status !== 'queued' ? (
                                  <Loader2 size={11.5} className="animate-spin wbx-pill__icon" aria-hidden="true" />
                                ) : (
                                  <span className="wbx-pill__dot" aria-hidden="true" />
                                )}
                                <span className="wbx-pill__label">{toneInfo.label}</span>
                              </span>
                              {showProgressBar && (
                                <span className="wbx-pill__pct tabular-nums">{pct}%</span>
                              )}
                            </span>
                          </span>
                        </StatusHoverPopover>
                      </div>
                    </td>
                    <td className="pq-col-ops" onClick={e => e.stopPropagation()}>
                      <div className="inline-flex items-center justify-end gap-1.5 whitespace-nowrap">
                        {running && (
                          <button
                            type="button"
                            onClick={() => void handleStop(task.id)}
                            className="pq-op-cta is-warn"
                            title="暂停/停止当前任务"
                          >
                            <span>暂停</span>
                          </button>
                        )}
                        {task.status === 'completed' && !showTrash && (() => {
                          const isLiveRefreshingRow = (task.live_refresh_runs || []).some(r => r.status === 'running');
                          return (
                          <>
                            <button
                              type="button"
                              onClick={() => {
                                setLiveRefreshTargets(LIVE_REFRESH_OPTIONS.map(o => o.key));
                                setDetailTask(task);
                                setDetailTab('live-refresh');
                              }}
                              className={`pq-op-mini-btn${isLiveRefreshingRow ? ' is-refreshing' : ''}`}
                              title="打开详情「实时刷新」子页，勾选数据源并实时查看进度与日志"
                            >
                              <RefreshCw size={11.5} className={isLiveRefreshingRow ? 'animate-spin' : ''} aria-hidden="true" />
                              <span>{isLiveRefreshingRow ? '刷新中' : '实时刷新'}</span>
                            </button>
                            <button
                              type="button"
                              disabled={inlineExcludeStates[task.id] === 'running'}
                              onClick={() => {
                                pendingExcludeTaskRef.current = task;
                                inlineExcludeInputRef.current?.click();
                              }}
                              className={`pq-op-mini-btn${
                                inlineExcludeStates[task.id] === 'running'
                                  ? ' is-refreshing'
                                  : inlineExcludeStates[task.id] === 'done'
                                    ? ' is-refresh-done'
                                    : inlineExcludeStates[task.id] === 'error'
                                      ? ' is-refresh-error'
                                      : ''
                              }`}
                              title="点击选择财务问题单剔除表（按类型分表，自动跳过问题单汇总表）"
                            >
                              {inlineExcludeStates[task.id] === 'running' ? (
                                <Loader2 size={11.5} className="animate-spin" aria-hidden="true" />
                              ) : inlineExcludeStates[task.id] === 'done' ? (
                                <Check size={11.5} aria-hidden="true" />
                              ) : inlineExcludeStates[task.id] === 'error' ? (
                                <AlertTriangle size={11.5} aria-hidden="true" />
                              ) : (
                                <Scissors size={11.5} aria-hidden="true" />
                              )}
                              <span>
                                {inlineExcludeStates[task.id] === 'running' ? '剔除中' : '问题单剔除'}
                              </span>
                            </button>
                            <button
                              type="button"
                              onClick={() => void handleOpenDir(task)}
                              className="pq-icon-btn"
                              title="打开本地结果目录"
                              aria-label="打开本地结果目录"
                            >
                              <FolderOpen size={13.5} aria-hidden="true" />
                            </button>
                            <button
                              type="button"
                              onClick={() => void handleDownload(task)}
                              className="pq-op-cta is-primary"
                            >
                              <span>下载</span>
                            </button>
                          </>
                          );
                        })()}
                        {(task.status === 'error' || task.status === 'interrupted') && !showTrash && (
                          <button
                            type="button"
                            onClick={() => void handleRetry(task.id)}
                            className="pq-op-cta is-primary"
                          >
                            <span>重试</span>
                          </button>
                        )}
                        {showTrash ? (
                          <>
                            <button
                              type="button"
                              onClick={() => void handleVisibility([task.id], true)}
                              className="pq-op-cta is-primary"
                            >
                              <span>恢复</span>
                            </button>
                            <span className="pq-op-sep" aria-hidden="true" />
                            <button
                              type="button"
                              onClick={() => {
                                setDeleteFilesFlag(true);
                                setDeleteTargets([task]);
                              }}
                              className="pq-icon-btn pq-delete-btn"
                              title="彻底删除"
                              aria-label="彻底删除"
                            >
                              <Trash2 size={13.5} aria-hidden="true" />
                            </button>
                          </>
                        ) : (
                          !running && (
                            <>
                              <span className="pq-op-sep" aria-hidden="true" />
                              <button
                                type="button"
                                onClick={() => void handleVisibility([task.id], false)}
                                className="pq-icon-btn"
                                title="移入已移除"
                                aria-label="移入已移除"
                              >
                                <X size={13.5} aria-hidden="true" />
                              </button>
                            </>
                          )
                        )}
                      </div>
                    </td>
                  </tr>
                );
              })}
              {!filteredTasks.length && (
                <tr>
                  <td colSpan={10} className="py-10 text-center text-xs text-[var(--wbx-text-muted)]">
                    {showTrash
                      ? '已移除回收站为空。'
                      : '暂无全职核算任务，请在上方选择城市和结算月份后点击「开始全职核算」。'}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>

      {/* 批次详情抽屉（1:1 复刻兼职 WorkbenchDrawer 全高适配布局） */}
      {detailTask && (() => {
        const materials: FulltimeMaterialItem[] =
          detailTask.materials && detailTask.materials.length > 0
            ? detailTask.materials
            : (detailTask.required_datasets || []).map(ds => ({
                key: ds,
                label: DATASET_CN[ds] || ds,
                status: ds === 'payment_binding' && detailTask.skip_payment_binding ? 'skipped' : 'pending',
                detail: ds === 'payment_binding' && detailTask.skip_payment_binding ? '已按选项跳过' : '等待开始',
              }));
        const readyCount = materials.filter(m => m.status === 'ready').length;
        const shortId = shortTaskCode(detailTask.id);
        const isRunningDetail = isTaskRunning(detailTask);
        const isDoneDetail = detailTask.status === 'completed';
        const isRetryableDetail = detailTask.status === 'error' || detailTask.status === 'interrupted';
        const detailIdx = filteredTasks.findIndex(item => item.id === detailTask.id);
        const prevDetailTask = detailIdx > 0 ? filteredTasks[detailIdx - 1] : null;
        const nextDetailTask = detailIdx >= 0 && detailIdx < filteredTasks.length - 1 ? filteredTasks[detailIdx + 1] : null;
        const statusTone = isDoneDetail
          ? 'is-done'
          : isRunningDetail
            ? 'is-running'
            : detailTask.status === 'interrupted'
              ? 'is-paused'
              : 'is-error';
        const statusText = isDoneDetail
          ? '已完成'
          : detailTask.status === 'queued'
            ? '排队中'
            : detailTask.status === 'preparing'
              ? '资料下载中'
              : detailTask.status === 'calculating'
                ? '核算生成中'
                : detailTask.status === 'interrupted'
                  ? '已中断'
                  : '核算异常';

        return (
          <WorkbenchDrawer
            wide
            title={`批次详情 · ${detailTask.city}`}
            onClose={() => setDetailTask(null)}
          >
            <div className="space-y-4">
              {/* 1. 顶部状态与快捷操作条（1:1 对齐兼职详情抽屉） */}
              <div className="pq-drawer__nav-bar">
                <div className="pq-drawer__nav-status">
                  <span className={`pq-status-pill ${statusTone}`}>{statusText}</span>
                  {(detailTask.warnings || []).length > 0 && (
                    <span className="pq-review-alert-chip tabular-nums">
                      提醒 {(detailTask.warnings || []).length} 项
                    </span>
                  )}
                  {detailTask.timing?.total_seconds != null && (
                    <span className="pq-drawer__meta-text tabular-nums">
                      用时 {formatDuration(detailTask.timing.total_seconds)}
                    </span>
                  )}
                </div>

                <div className="pq-drawer__nav-actions">
                  {isDoneDetail && (
                    <>
                      <button
                        type="button"
                        className="wbx-btn wbx-btn--sm"
                        onClick={() => void handleDownloadRoster(detailTask)}
                        title="导出 5 表发薪名单与薪资方案判定表"
                      >
                        <ListChecks size={13} aria-hidden="true" />
                        <span>导出发薪名单</span>
                      </button>
                      <button
                        type="button"
                        className="wbx-btn wbx-btn--sm"
                        disabled={importingPlan}
                        onClick={() => {
                          setPlanImportTask(detailTask);
                          planFileInputRef.current?.click();
                        }}
                        title="上传整理好的薪资方案与首跑日期，原位回填（免重下载）"
                      >
                        {importingPlan && planImportTask?.id === detailTask.id ? (
                          <Loader2 size={13} className="animate-spin" aria-hidden="true" />
                        ) : (
                          <Upload size={13} aria-hidden="true" />
                        )}
                        <span>
                          {detailTask.salary_plan_info
                            ? `更新薪资方案(${detailTask.salary_plan_info.filled_plan_rows || 0})`
                            : '导入薪资方案'}
                        </span>
                      </button>
                      <button
                        type="button"
                        className="wbx-btn wbx-btn--sm"
                        onClick={() => void handleOpenDir(detailTask)}
                      >
                        <FolderOpen size={13} aria-hidden="true" />
                        <span>打开目录</span>
                      </button>
                      <button
                        type="button"
                        className="wbx-btn wbx-btn--primary wbx-btn--sm"
                        onClick={() => void handleDownload(detailTask)}
                      >
                        <Download size={13} aria-hidden="true" />
                        <span>下载工资表</span>
                      </button>
                    </>
                  )}
                  {isRetryableDetail && (
                    <button
                      type="button"
                      className="wbx-btn wbx-btn--primary wbx-btn--sm"
                      onClick={() => void handleRetry(detailTask.id)}
                    >
                      <RotateCw size={12.5} aria-hidden="true" />
                      <span>重新核算</span>
                    </button>
                  )}
                  {isRunningDetail && (
                    <button
                      type="button"
                      className="wbx-btn wbx-btn--danger wbx-btn--sm"
                      onClick={() => void handleStop(detailTask.id)}
                    >
                      <Square size={11.5} aria-hidden="true" />
                      <span>暂停任务</span>
                    </button>
                  )}
                  {filteredTasks.length > 1 && detailIdx >= 0 && (
                    <div className="pq-drawer__pager" aria-label="切换相邻批次">
                      <button
                        type="button"
                        className="wbx-btn wbx-btn--sm wbx-btn--ghost"
                        disabled={!prevDetailTask}
                        aria-label="上一条批次"
                        onClick={() => prevDetailTask && setDetailTask(prevDetailTask)}
                      >
                        <ChevronLeft size={14} aria-hidden="true" />
                        <span>上一条</span>
                      </button>
                      <span className="pq-drawer__pager-pos tabular-nums">
                        {detailIdx + 1} / {filteredTasks.length}
                      </span>
                      <button
                        type="button"
                        className="wbx-btn wbx-btn--sm wbx-btn--ghost"
                        disabled={!nextDetailTask}
                        aria-label="下一条批次"
                        onClick={() => nextDetailTask && setDetailTask(nextDetailTask)}
                      >
                        <span>下一条</span>
                        <ChevronRight size={14} aria-hidden="true" />
                      </button>
                    </div>
                  )}
                </div>
              </div>

              {isRunningDetail && (
                <div className="flex items-center justify-between gap-3 px-4 py-2.5 rounded-xl border border-sky-200 bg-sky-50/80 text-xs text-sky-800">
                  <div className="flex items-center gap-2 min-w-0">
                    <Loader2 size={14} className="animate-spin shrink-0 text-sky-600" />
                    <span className="truncate">{detailTask.current_action}（{Math.round(detailTask.progress || 0)}%）</span>
                  </div>
                  <button
                    type="button"
                    onClick={() => void handleStop(detailTask.id)}
                    className="h-7 px-3 rounded-lg border border-amber-300 bg-amber-50 text-amber-700 font-medium shrink-0 inline-flex items-center gap-1 hover:bg-amber-100"
                  >
                    <Square size={11} />
                    <span>暂停任务</span>
                  </button>
                </div>
              )}

              {/* 3×2 业务摘要网格 */}
              <dl className="pq-drawer__facts pq-drawer__facts--six">
                <div>
                  <dt>城市</dt>
                  <dd className="font-semibold">{detailTask.city}</dd>
                </div>
                <div>
                  <dt>结算周期</dt>
                  <dd className="tabular-nums">
                    {detailTask.start && detailTask.end ? `${detailTask.start.slice(5).replace('-', '.')} - ${detailTask.end.slice(5).replace('-', '.')}` : detailTask.month}
                  </dd>
                </div>
                <div>
                  <dt>结算类型</dt>
                  <dd>
                    <span>全职月结</span>
                    <span className="pq-fact-chip is-id-only">
                      {detailTask.uses_all_city_send ? '全城送' : '全量账单'}
                    </span>
                  </dd>
                </div>
                <div>
                  <dt>总单量</dt>
                  <dd
                    className="tabular-nums font-semibold"
                    title={(() => {
                      const o = resolveTaskTotalOrders(detailTask);
                      return o != null ? `精确总单量：${o.toLocaleString('zh-CN')}` : undefined;
                    })()}
                  >
                    {formatOrderCountW(resolveTaskTotalOrders(detailTask))}
                  </dd>
                </div>
                <div>
                  <dt>人数</dt>
                  <dd className="tabular-nums font-semibold">
                    {detailTask.stats?.riders != null ? detailTask.stats.riders : '—'}
                  </dd>
                </div>
                <div>
                  <dt>归档整理</dt>
                  <dd className="tabular-nums font-semibold">
                    {(() => {
                      const items = Array.isArray(detailTask.audit_backup_items) ? detailTask.audit_backup_items : [];
                      const legacy = Array.isArray(detailTask.audit_backups) ? detailTask.audit_backups : [];
                      const tot = items.length > 0 ? items.length : legacy.length;
                      const done = items.length > 0 ? items.filter(it => it.status === 'done').length : legacy.length;
                      const err = items.filter(it => it.status === 'error').length;
                      const pending = Boolean(detailTask.audit_backups_pending) || items.some(it => it.status === 'running' || it.status === 'pending');
                      if (tot === 0 && !pending) return '—';
                      if (pending) {
                        return (
                          <span className="inline-flex items-center gap-1 text-blue-600">
                            <Loader2 size={11.5} className="animate-spin" />
                            <span>{tot > 0 ? `${done}/${tot} 处理中` : '处理中'}</span>
                          </span>
                        );
                      }
                      if (err > 0) {
                        return <span className="text-amber-600">{done}/{tot}（{err}异常）</span>;
                      }
                      return <span className="text-emerald-600">{done}/{tot} 已完成</span>;
                    })()}
                  </dd>
                </div>
                <div>
                  <dt>任务编号</dt>
                  <dd className="tabular-nums">
                    <span className="font-mono">{shortId}</span>
                    <button
                      type="button"
                      className="pq-mini-copy-btn"
                      title={`复制任务编号：${shortId}`}
                      onClick={() => {
                        void copyTextToClipboard(shortId).then(ok => {
                          if (ok) {
                            setCopiedId(true);
                            showToast(`已复制任务编号：${shortId}`, 'success');
                            window.setTimeout(() => setCopiedId(false), 1600);
                          }
                        });
                      }}
                    >
                      {copiedId ? <Check size={12} className="text-emerald-600" /> : <Copy size={12} />}
                    </button>
                  </dd>
                </div>
              </dl>

              {/* 四标签页：执行动态 / 复核摘要 / 实时刷新 / 问题单剔除 */}
              <div className="flex items-center gap-5 border-b border-[var(--wbx-border)] px-1">
                <button
                  type="button"
                  onClick={() => setDetailTab('activity')}
                  className={`pb-2.5 text-xs font-medium inline-flex items-center gap-1.5 border-b-2 transition cursor-pointer ${
                    detailTab === 'activity'
                      ? 'border-[var(--wbx-primary)] text-[var(--wbx-primary)] font-semibold'
                      : 'border-transparent text-[var(--wbx-text-muted)] hover:text-[var(--wbx-text)]'
                  }`}
                >
                  <Terminal size={13.5} />
                  <span>执行动态</span>
                  <span className="px-1.5 py-0.5 rounded-full text-[10.5px] bg-[var(--wbx-primary-soft)] text-[var(--wbx-primary)] tabular-nums">
                    {(detailTask.logs || []).length}
                  </span>
                </button>
                <button
                  type="button"
                  onClick={() => setDetailTab('review')}
                  className={`pb-2.5 text-xs font-medium inline-flex items-center gap-1.5 border-b-2 transition cursor-pointer ${
                    detailTab === 'review'
                      ? 'border-[var(--wbx-primary)] text-[var(--wbx-primary)] font-semibold'
                      : 'border-transparent text-[var(--wbx-text-muted)] hover:text-[var(--wbx-text)]'
                  }`}
                >
                  <ListChecks size={13.5} />
                  <span>复核摘要</span>
                </button>
                <button
                  type="button"
                  onClick={() => setDetailTab('live-refresh')}
                  className={`pb-2.5 text-xs font-medium inline-flex items-center gap-1.5 border-b-2 transition cursor-pointer ${
                    detailTab === 'live-refresh'
                      ? 'border-[var(--wbx-primary)] text-[var(--wbx-primary)] font-semibold'
                      : 'border-transparent text-[var(--wbx-text-muted)] hover:text-[var(--wbx-text)]'
                  }`}
                >
                  <RefreshCw
                    size={13}
                    className={(detailTask.live_refresh_runs || []).some(r => r.status === 'running') ? 'animate-spin' : ''}
                  />
                  <span>实时刷新</span>
                  {(detailTask.live_refresh_runs || []).length > 0 && (
                    <span className="px-1.5 py-0.5 rounded-full text-[10.5px] bg-[var(--wbx-primary-soft)] text-[var(--wbx-primary)] tabular-nums">
                      {(detailTask.live_refresh_runs || []).length}
                    </span>
                  )}
                </button>
                <button
                  type="button"
                  onClick={() => setDetailTab('exclude')}
                  className={`pb-2.5 text-xs font-medium inline-flex items-center gap-1.5 border-b-2 transition cursor-pointer ${
                    detailTab === 'exclude'
                      ? 'border-[var(--wbx-primary)] text-[var(--wbx-primary)] font-semibold'
                      : 'border-transparent text-[var(--wbx-text-muted)] hover:text-[var(--wbx-text)]'
                  }`}
                >
                  <Scissors size={13.5} />
                  <span>问题单剔除</span>
                </button>
              </div>

              {detailTab === 'activity' && (
                <div className="space-y-4">
                  <div className="grid grid-cols-2 sm:grid-cols-4 gap-2.5">
                    <div className="p-3 rounded-xl border border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)]/60">
                      <div className="text-[11px] text-[var(--wbx-text-muted)] flex items-center gap-1">
                        <Clock3 size={12} /> 总耗时
                      </div>
                      <div className="text-sm font-semibold text-[var(--wbx-text)] tabular-nums mt-1">
                        {formatDuration(detailTask.timing?.total_seconds)}
                      </div>
                    </div>
                    <div className="p-3 rounded-xl border border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)]/60">
                      <div className="text-[11px] text-[var(--wbx-text-muted)]">资料下载</div>
                      <div className="text-sm font-semibold text-[var(--wbx-text)] tabular-nums mt-1">
                        {formatDuration(detailTask.timing?.download_seconds)}
                      </div>
                    </div>
                    <div className="p-3 rounded-xl border border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)]/60">
                      <div className="text-[11px] text-[var(--wbx-text-muted)]">核算生成</div>
                      <div className="text-sm font-semibold text-[var(--wbx-text)] tabular-nums mt-1">
                        {formatDuration(detailTask.timing?.calc_seconds)}
                      </div>
                    </div>
                    <div className="p-3 rounded-xl border border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)]/60">
                      <div className="text-[11px] text-[var(--wbx-text-muted)]">资料清单</div>
                      <div className="text-sm font-semibold text-emerald-700 tabular-nums mt-1">
                        {readyCount} / {materials.length} 成功
                      </div>
                    </div>
                  </div>

                  {/* 资料下载与准备清单表格（支持逐项下载、打包下载、打开本地目录） */}
                  <div className="rounded-xl border border-[var(--wbx-border)] bg-[var(--wbx-surface)] overflow-hidden shadow-xs">
                    <div className="px-4 py-2.5 border-b border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)]/70 flex items-center justify-between gap-2 flex-wrap">
                      <div className="text-[12.5px] font-semibold text-[var(--wbx-text)] inline-flex items-center gap-2">
                        <span>资料下载与准备清单</span>
                        <span className="px-2 py-0.5 rounded-full text-[11px] font-medium bg-[var(--wbx-surface)] border border-[var(--wbx-border)] text-[var(--wbx-text-muted)] tabular-nums">
                          {readyCount} / {materials.length} 就绪
                        </span>
                      </div>
                      <div className="flex items-center gap-1.5">
                        <button
                          type="button"
                          disabled={readyCount === 0}
                          onClick={() => void handleDownloadAllMaterials(detailTask)}
                          className="h-7 px-2.5 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface)] hover:bg-[var(--wbx-surface-subtle)] disabled:opacity-45 text-[11.5px] font-medium text-[var(--wbx-text-secondary)] inline-flex items-center gap-1 transition"
                          title="将本批次所有已就绪的原始资料打包为 ZIP 下载"
                        >
                          <Download size={12} />
                          <span>打包下载</span>
                        </button>
                        <button
                          type="button"
                          disabled={readyCount === 0 && !detailTask.output_dir}
                          onClick={() => void handleOpenMaterialsDir(detailTask)}
                          className="h-7 px-2.5 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface)] hover:bg-[var(--wbx-surface-subtle)] disabled:opacity-45 text-[11.5px] font-medium text-[var(--wbx-text-secondary)] inline-flex items-center gap-1 transition"
                          title="打开原始资料所在目录"
                        >
                          <FolderOpen size={12} />
                          <span>打开目录</span>
                        </button>
                      </div>
                    </div>
                    <div className="overflow-x-auto max-h-72 overflow-y-auto">
                      <table className="w-full text-left border-collapse text-xs">
                        <thead>
                          <tr className="border-b border-[var(--wbx-border)] text-[var(--wbx-text-muted)] bg-[var(--wbx-surface)] sticky top-0">
                            <th className="py-2 px-4 font-medium">资料项</th>
                            <th className="py-2 px-3 font-medium">状态</th>
                            <th className="py-2 px-3 font-medium">耗时</th>
                            <th className="py-2 px-3 font-medium">文件 / 说明</th>
                            <th className="py-2 px-3 font-medium text-right">操作</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-[var(--wbx-border)]">
                          {materials.map(m => {
                            const ms = materialStatusMeta(m.status);
                            return (
                              <tr key={m.key}>
                                <td className="py-2.5 px-4 font-medium text-[var(--wbx-text)]">{m.label}</td>
                                <td className="py-2.5 px-3">
                                  <span className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full border text-[11px] font-medium ${ms.cls}`}>
                                    {m.status === 'running' && <Loader2 size={10} className="animate-spin" />}
                                    {ms.label}
                                  </span>
                                </td>
                                <td className="py-2.5 px-3 tabular-nums text-[var(--wbx-text-muted)]">
                                  {formatDuration(m.elapsed_seconds)}
                                </td>
                                <td className="py-2.5 px-3 text-[var(--wbx-text-muted)] truncate max-w-[220px]" title={m.filename || m.detail || ''}>
                                  {m.filename || m.detail || '—'}
                                </td>
                                <td className="py-2.5 px-3 text-right">
                                  {m.status === 'ready' && m.run_id && m.file_id ? (
                                    <button
                                      type="button"
                                      onClick={() => void handleDownloadMaterial(detailTask, m)}
                                      className="text-[11px] text-[var(--wbx-primary)] hover:underline inline-flex items-center gap-0.5"
                                    >
                                      <Download size={11} />
                                      <span>下载</span>
                                    </button>
                                  ) : (
                                    <span className="text-[var(--wbx-text-subtle)]">—</span>
                                  )}
                                </td>
                              </tr>
                            );
                          })}
                        </tbody>
                      </table>
                    </div>
                  </div>

                  {/* 关键节点与执行日志（复用兼职去重折叠逻辑，支持一键复制） */}
                  {(() => {
                    const { business: cleanLogs } = businessLogEntries(detailTask.logs || []);
                    return (
                      <div className="rounded-xl border border-[var(--wbx-border)] bg-[var(--wbx-surface)] overflow-hidden shadow-xs">
                        <div className="px-4 py-2.5 border-b border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)]/70 flex items-center justify-between">
                          <span className="text-[12.5px] font-semibold text-[var(--wbx-text)] inline-flex items-center gap-2">
                            <span>关键节点与执行日志</span>
                            <span className="px-2 py-0.5 rounded-full text-[11px] font-medium bg-[var(--wbx-surface)] border border-[var(--wbx-border)] text-[var(--wbx-text-muted)] tabular-nums">
                              {cleanLogs.length} 条
                            </span>
                          </span>
                          {cleanLogs.length > 0 && (
                            <button
                              type="button"
                              onClick={() => {
                                const text = cleanLogs
                                  .map(l => `[${l.time || ''}] [${l.level}] ${l.text}${l.count > 1 ? ` (×${l.count})` : ''}`)
                                  .join('\n');
                                void copyTextToClipboard(text).then(ok => {
                                  if (ok) {
                                    setCopiedLogs(true);
                                    showToast('已复制执行日志', 'success');
                                    window.setTimeout(() => setCopiedLogs(false), 1600);
                                  }
                                });
                              }}
                              className="text-[11.5px] text-[var(--wbx-primary)] hover:underline inline-flex items-center gap-1"
                            >
                              {copiedLogs ? <Check size={12} /> : <Copy size={12} />}
                              <span>{copiedLogs ? '已复制' : '复制日志'}</span>
                            </button>
                          )}
                        </div>
                        <div className="p-3.5 space-y-1.5 max-h-64 overflow-y-auto font-mono text-[12px] leading-relaxed bg-[var(--wbx-surface-subtle)]/40">
                          {cleanLogs.map((l, idx) => (
                            <div
                              key={idx}
                              className={`flex items-start gap-2 ${
                                l.level === 'ERROR'
                                  ? 'text-rose-600'
                                  : l.level === 'WARN'
                                    ? 'text-amber-600'
                                    : l.level === 'SUCCESS'
                                      ? 'text-emerald-700 font-medium'
                                      : 'text-[var(--wbx-text-secondary)]'
                              }`}
                            >
                              <span className="text-[var(--wbx-text-subtle)] shrink-0 tabular-nums">• {l.time}</span>
                              <span className="min-w-0 break-words flex-1">{l.text}</span>
                              {l.count > 1 && (
                                <span className="shrink-0 px-1.5 py-0.2 rounded-full text-[10.5px] bg-[var(--wbx-surface)] border border-[var(--wbx-border)] text-[var(--wbx-text-muted)] tabular-nums">
                                  ×{l.count}
                                </span>
                              )}
                            </div>
                          ))}
                          {!cleanLogs.length && (
                            <div className="text-[var(--wbx-text-muted)]">暂无日志记录</div>
                          )}
                        </div>
                      </div>
                    );
                  })()}
                </div>
              )}

              {detailTab === 'review' && (() => {
                const st = detailTask.stats;
                const isSanyaAllCity = detailTask.city === '三亚';
                const isShenzhenWalmart = detailTask.city === '深圳';
                const isNingboExternal = detailTask.city === '宁波';
                const isDongguanRtmart = detailTask.city === '东莞';
                const isTianjinSpecial = detailTask.city === '天津';
                const isBeijingSpecial = detailTask.city === '北京';
                const isSepDiffCity = detailTask.city === '上海' || detailTask.city === '广州';
                const summarySheetSet = new Set([
                  '骑手账单调整明细',
                  '配送所得表',
                  '基本提成',
                  '所有补贴',
                  '所有扣款',
                  '安全基金',
                  '外单奖励明细',
                ]);
                const allSheets = Object.entries(st?.written_sheets || {});
                const summarySheets = allSheets.filter(([name]) => summarySheetSet.has(name));
                const sourceSheets = allSheets.filter(([name]) => !summarySheetSet.has(name));
                const auditList = Array.isArray(detailTask.audit_backups) ? detailTask.audit_backups : [];
                const abn = st?.abnormal_counts;

                return (
                <div className="space-y-3.5">
                  {(detailTask.warnings || []).length > 0 && (
                    <div className="p-3 rounded-xl border border-amber-200 bg-amber-50/80 space-y-1">
                      <div className="text-xs font-semibold text-amber-800 flex items-center gap-1.5">
                        <AlertTriangle size={13.5} />
                        <span>非核心资料缺失提醒（已继续生成工资表）</span>
                      </div>
                      <ul className="list-disc pl-5 text-xs text-amber-700 space-y-0.5">
                        {(detailTask.warnings || []).map((w, i) => (
                          <li key={i}>{w}</li>
                        ))}
                      </ul>
                    </div>
                  )}

                  {/* 顶部 4 格核心 KPI */}
                  <div className="grid grid-cols-2 sm:grid-cols-4 gap-2.5">
                    <div className="p-3 rounded-xl border border-[var(--wbx-border)] bg-[var(--wbx-surface)] shadow-2xs relative overflow-hidden">
                      <div className="absolute inset-x-0 top-0 h-0.5 bg-[var(--wbx-primary)]/75" />
                      <div className="text-[11px] font-medium text-[var(--wbx-text-muted)]">全员去重人数</div>
                      <div className="text-[17px] font-bold text-[var(--wbx-text)] tabular-nums mt-1 leading-tight">
                        {st?.riders != null ? st.riders.toLocaleString('zh-CN') : '—'}
                        {st?.riders != null && <span className="text-[11.5px] font-normal text-[var(--wbx-text-muted)] ml-1">人</span>}
                      </div>
                      <div className="text-[11px] text-[var(--wbx-text-subtle)] tabular-nums mt-1">
                        发薪名单 {st?.roster_rows != null ? `${st.roster_rows.toLocaleString('zh-CN')} 行` : '—'}
                      </div>
                    </div>

                    <div className="p-3 rounded-xl border border-[var(--wbx-border)] bg-[var(--wbx-surface)] shadow-2xs relative overflow-hidden">
                      <div className="absolute inset-x-0 top-0 h-0.5 bg-emerald-500/75" />
                      <div className="text-[11px] font-medium text-[var(--wbx-text-muted)]">有效完成单</div>
                      <div className="text-[17px] font-bold text-[var(--wbx-text)] tabular-nums mt-1 leading-tight">
                        {st?.delivery_valid_orders != null ? st.delivery_valid_orders.toLocaleString('zh-CN') : '—'}
                        {st?.delivery_valid_orders != null && <span className="text-[11.5px] font-normal text-[var(--wbx-text-muted)] ml-1">单</span>}
                      </div>
                      <div className="text-[11px] text-[var(--wbx-text-subtle)] tabular-nums mt-1">
                        不准时 {st?.delivery_late_orders != null ? `${st.delivery_late_orders.toLocaleString('zh-CN')} 单` : '—'}
                      </div>
                    </div>

                    <div className="p-3 rounded-xl border border-[var(--wbx-border)] bg-[var(--wbx-surface)] shadow-2xs relative overflow-hidden">
                      <div className="absolute inset-x-0 top-0 h-0.5 bg-slate-400/75" />
                      <div className="text-[11px] font-medium text-[var(--wbx-text-muted)]">排除 0 单骑手</div>
                      <div className="text-[17px] font-bold text-[var(--wbx-text)] tabular-nums mt-1 leading-tight">
                        {st?.excluded_zero_bill_riders != null ? st.excluded_zero_bill_riders.toLocaleString('zh-CN') : '—'}
                        {st?.excluded_zero_bill_riders != null && <span className="text-[11.5px] font-normal text-[var(--wbx-text-muted)] ml-1">人</span>}
                      </div>
                      <div className="text-[11px] text-[var(--wbx-text-subtle)] tabular-nums mt-1">
                        跨站合并 {st?.cross_riders ?? 0} 人 / {st?.merged_cross_days ?? 0} 条
                      </div>
                    </div>

                    <div className="p-3 rounded-xl border border-[var(--wbx-border)] bg-[var(--wbx-surface)] shadow-2xs relative overflow-hidden">
                      <div className="absolute inset-x-0 top-0 h-0.5 bg-amber-500/80" />
                      <div className="text-[11px] font-medium text-[var(--wbx-text-muted)]">活跃异常预警</div>
                      <div className="text-[17px] font-bold text-[var(--wbx-text)] tabular-nums mt-1 leading-tight">
                        {abn?.abnormal_no_exit != null ? abn.abnormal_no_exit.toLocaleString('zh-CN') : '—'}
                        {abn?.abnormal_no_exit != null && <span className="text-[11.5px] font-normal text-amber-700 ml-1">人无离职</span>}
                      </div>
                      <div className="text-[11px] text-[var(--wbx-text-subtle)] tabular-nums mt-1 truncate" title={st?.abnormal_latest_date_n ? `最新有单日 N=${st.abnormal_latest_date_n}` : ''}>
                        有离职 {abn?.abnormal_with_exit ?? '—'} · 正常 {abn?.normal ?? '—'}
                      </div>
                    </div>
                  </div>

                  {/* 仅三亚城市显示：全城送专属核算口径 */}
                  {isSanyaAllCity && (
                    <div className="px-4 py-2.5 rounded-xl border border-sky-200/90 bg-sky-50/70 flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2">
                        <span className="inline-flex items-center px-2 py-0.5 rounded-md bg-sky-600 text-white text-[11px] font-semibold tracking-wide">
                          全城送
                        </span>
                        <span className="text-xs font-medium text-sky-900">
                          三亚全城送专属核算口径已生效（配送单筛选 + 运单距离回填）
                        </span>
                      </div>
                      <div className="flex items-center gap-3 text-xs text-sky-800 tabular-nums">
                        {st?.orders != null && (
                          <span>全城送单量 <strong className="font-semibold">{st.orders.toLocaleString('zh-CN')}</strong> 单</span>
                        )}
                        {st?.distance_matched != null && (
                          <span>距离匹配 <strong className="font-semibold">{st.distance_matched.toLocaleString('zh-CN')}</strong> 条</span>
                        )}
                      </div>
                    </div>
                  )}

                  {/* 仅深圳城市显示：沃尔玛补贴 & 大鹏较场尾南澳商家补贴专属核算口径 */}
                  {isShenzhenWalmart && (
                    <div className="space-y-2">
                      <div className="px-4 py-2.5 rounded-xl border border-emerald-200/90 bg-emerald-50/70 flex flex-wrap items-center justify-between gap-2">
                        <div className="flex items-center gap-2">
                          <span className="inline-flex items-center px-2 py-0.5 rounded-md bg-emerald-600 text-white text-[11px] font-semibold tracking-wide">
                            沃尔玛补贴
                          </span>
                          <span className="text-xs font-medium text-emerald-900">
                            深圳沃尔玛补贴专属核算口径已生效（配送单已完成单筛选，门店名称以「沃尔玛」开头，已去重剔除欺诈单）
                          </span>
                        </div>
                        <div className="flex flex-wrap items-center gap-3 text-xs text-emerald-800 tabular-nums">
                          <span>
                            沃尔玛单量{' '}
                            <strong className="font-semibold">
                              {(st?.walmart_subsidy_rows ?? st?.written_sheets?.['沃尔玛补贴'] ?? 0).toLocaleString('zh-CN')}
                            </strong>{' '}
                            单
                          </span>
                          {st?.walmart_subsidy_stores != null && (
                            <span>
                              覆盖门店 <strong className="font-semibold">{st.walmart_subsidy_stores.toLocaleString('zh-CN')}</strong> 家
                            </span>
                          )}
                          {st?.walmart_subsidy_riders != null && (
                            <span>
                              涉及骑手 <strong className="font-semibold">{st.walmart_subsidy_riders.toLocaleString('zh-CN')}</strong> 人
                            </span>
                          )}
                          {(st?.walmart_subsidy_fraud_excluded ?? 0) > 0 && (
                            <span>
                              剔除欺诈单 <strong className="font-semibold">{st!.walmart_subsidy_fraud_excluded!.toLocaleString('zh-CN')}</strong> 单
                            </span>
                          )}
                        </div>
                      </div>

                      <div className="px-4 py-2.5 rounded-xl border border-teal-200/90 bg-teal-50/70 flex flex-wrap items-center justify-between gap-2">
                        <div className="flex items-center gap-2">
                          <span className="inline-flex items-center px-2 py-0.5 rounded-md bg-teal-600 text-white text-[11px] font-semibold tracking-wide">
                            大鹏商家补贴
                          </span>
                          <span className="text-xs font-medium text-teal-900">
                            已将大鹏站已完成单全量写入「大鹏较场尾南澳商家补贴」（保留公式列，待人工筛选剔除）
                          </span>
                        </div>
                        <div className="flex flex-wrap items-center gap-3 text-xs text-teal-800 tabular-nums">
                          <span>
                            大鹏全站单量{' '}
                            <strong className="font-semibold">
                              {(st?.dapeng_subsidy_rows ?? st?.written_sheets?.['大鹏较场尾南澳商家补贴'] ?? 0).toLocaleString('zh-CN')}
                            </strong>{' '}
                            单
                          </span>
                          {st?.dapeng_subsidy_riders != null && (
                            <span>
                              涉及骑手 <strong className="font-semibold">{st.dapeng_subsidy_riders.toLocaleString('zh-CN')}</strong> 人
                            </span>
                          )}
                          {(st?.dapeng_subsidy_fraud_excluded ?? 0) > 0 && (
                            <span>
                              剔除欺诈单 <strong className="font-semibold">{st!.dapeng_subsidy_fraud_excluded!.toLocaleString('zh-CN')}</strong> 单
                            </span>
                          )}
                        </div>
                      </div>
                    </div>
                  )}

                  {/* 仅宁波城市显示：6 品牌外单与外单奖励明细 */}
                  {isNingboExternal && (
                    <div className="px-4 py-2.5 rounded-xl border border-indigo-200/90 bg-indigo-50/70 flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2">
                        <span className="inline-flex items-center px-2 py-0.5 rounded-md bg-indigo-600 text-white text-[11px] font-semibold tracking-wide">
                          外单奖励
                        </span>
                        <span className="text-xs font-medium text-indigo-900">
                          宁波品牌外单已聚合写入「基本提成」并同步延展「外单奖励明细」公式
                        </span>
                      </div>
                      <div className="flex flex-wrap items-center gap-2.5 text-xs text-indigo-800 tabular-nums">
                        {Object.entries(st?.ningbo_brand_totals || {})
                          .filter(([, cnt]) => cnt > 0)
                          .map(([brand, cnt]) => (
                            <span key={brand}>
                              {brand} <strong className="font-semibold">{cnt.toLocaleString('zh-CN')}</strong>
                            </span>
                          ))}
                        {st?.written_sheets?.['外单奖励明细'] != null && (
                          <span>
                            明细 <strong className="font-semibold">{st.written_sheets['外单奖励明细'].toLocaleString('zh-CN')}</strong> 行
                          </span>
                        )}
                      </div>
                    </div>
                  )}

                  {/* 仅东莞城市显示：大润发奖励 & 骑手详情统计 */}
                  {isDongguanRtmart && (
                    <div className="px-4 py-2.5 rounded-xl border border-amber-200/90 bg-amber-50/70 flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2">
                        <span className="inline-flex items-center px-2 py-0.5 rounded-md bg-amber-600 text-white text-[11px] font-semibold tracking-wide">
                          东莞专属
                        </span>
                        <span className="text-xs font-medium text-amber-900">
                          大润发奖励（≥4km 按 1.5 元/单）与骑手详情统计（好评数/好评率区间汇总）已自动写入
                        </span>
                      </div>
                      <div className="flex flex-wrap items-center gap-3 text-xs text-amber-800 tabular-nums">
                        <span>
                          大润发单量{' '}
                          <strong className="font-semibold">
                            {(st?.dongguan_rtmart_rows ?? st?.written_sheets?.['大润发奖励'] ?? 0).toLocaleString('zh-CN')}
                          </strong>{' '}
                          单
                        </span>
                        {st?.dongguan_rtmart_ge4_rows != null && (
                          <span>
                            ≥4km 达标 <strong className="font-semibold">{st.dongguan_rtmart_ge4_rows.toLocaleString('zh-CN')}</strong> 单
                          </span>
                        )}
                        <span>
                          骑手统计{' '}
                          <strong className="font-semibold">
                            {(st?.dongguan_rider_stats_rows ?? st?.written_sheets?.['骑手详情统计'] ?? 0).toLocaleString('zh-CN')}
                          </strong>{' '}
                          人
                        </span>
                      </div>
                    </div>
                  )}

                  {/* 仅天津城市显示：距离补贴（线下）+ 大润发有效出勤 + 线上活动收入 */}
                  {isTianjinSpecial && (
                    <div className="px-4 py-2.5 rounded-xl border border-violet-200/90 bg-violet-50/70 flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2">
                        <span className="inline-flex items-center px-2 py-0.5 rounded-md bg-violet-600 text-white text-[11px] font-semibold tracking-wide">
                          天津专属
                        </span>
                        <span className="text-xs font-medium text-violet-900">
                          距离补贴（≥5km 非大润发，2 元/单）、大润发有效出勤与线上活动收入已自动回填
                        </span>
                      </div>
                      <div className="flex flex-wrap items-center gap-3 text-xs text-violet-800 tabular-nums">
                        <span>
                          距离补贴{' '}
                          <strong className="font-semibold">
                            {(st?.tianjin_distance_subsidy_rows ?? st?.written_sheets?.['距离补贴（线下）'] ?? 0).toLocaleString('zh-CN')}
                          </strong>{' '}
                          单
                        </span>
                        <span>
                          大润发出勤{' '}
                          <strong className="font-semibold">
                            {(st?.tianjin_rtmart_att_rows ?? st?.written_sheets?.['大润发有效出勤'] ?? 0).toLocaleString('zh-CN')}
                          </strong>{' '}
                          条
                        </span>
                        {(st?.written_sheets?.['线上内推'] ?? st?.written_sheets?.['线上活动收入']) != null && (
                          <span>
                            线上内推{' '}
                            <strong className="font-semibold">
                              {(st?.written_sheets?.['线上内推'] ?? st?.written_sheets?.['线上活动收入'] ?? 0).toLocaleString('zh-CN')}
                            </strong>{' '}
                            条
                          </span>
                        )}
                      </div>
                    </div>
                  )}

                  {/* 仅北京城市显示：线上内推 */}
                  {isBeijingSpecial && (st?.written_sheets?.['线上内推'] ?? st?.written_sheets?.['线上活动收入']) != null && (
                    <div className="px-4 py-2.5 rounded-xl border border-blue-200/90 bg-blue-50/70 flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2">
                        <span className="inline-flex items-center px-2 py-0.5 rounded-md bg-blue-600 text-white text-[11px] font-semibold tracking-wide">
                          线上内推
                        </span>
                        <span className="text-xs font-medium text-blue-900">
                          北京线上内推底表已自动回填并延展内置公式
                        </span>
                      </div>
                      <div className="text-xs text-blue-800 tabular-nums">
                        写入{' '}
                        <strong className="font-semibold">
                          {(st?.written_sheets?.['线上内推'] ?? st?.written_sheets?.['线上活动收入'] ?? 0).toLocaleString('zh-CN')}
                        </strong>{' '}
                        条
                      </div>
                    </div>
                  )}

                  {/* 仅上海 / 广州城市显示：取送分离差价 */}
                  {isSepDiffCity && (
                    <div className="px-4 py-2.5 rounded-xl border border-cyan-200/90 bg-cyan-50/70 flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2">
                        <span className="inline-flex items-center px-2 py-0.5 rounded-md bg-cyan-600 text-white text-[11px] font-semibold tracking-wide">
                          取送分离差价
                        </span>
                        <span className="text-xs font-medium text-cyan-900">
                          {detailTask.city}取送分离基准配送费表已按站点×订单标签自动聚合写入
                        </span>
                      </div>
                      <div className="text-xs text-cyan-800 tabular-nums">
                        基准规则{' '}
                        <strong className="font-semibold">
                          {(st?.separation_price_diff_rows ?? st?.written_sheets?.['取送分离差价'] ?? 0).toLocaleString('zh-CN')}
                        </strong>{' '}
                        条
                      </div>
                    </div>
                  )}

                  {/* 各工作表写入行数核对：核算汇总表 vs 业务底表双栏分组 */}
                  {allSheets.length > 0 && (
                    <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                      <div className="rounded-xl border border-[var(--wbx-border)] bg-[var(--wbx-surface)] overflow-hidden">
                        <div className="px-3.5 py-2 bg-[var(--wbx-surface-subtle)]/70 border-b border-[var(--wbx-border)] flex items-center justify-between">
                          <span className="text-xs font-semibold text-[var(--wbx-text)]">核算汇总表</span>
                          <span className="text-[11px] px-1.5 py-0.5 rounded bg-emerald-50 text-emerald-700 border border-emerald-200/80">
                            内置公式完整保留
                          </span>
                        </div>
                        <div className="divide-y divide-dashed divide-[var(--wbx-border)]/70 px-3.5 py-1">
                          {summarySheets.map(([sname, cnt]) => (
                            <div key={sname} className="flex items-center justify-between py-1.5 text-xs">
                              <span className="text-[var(--wbx-text-secondary)]">{sname}</span>
                              <span className="tabular-nums font-semibold text-[var(--wbx-text)]">
                                {cnt.toLocaleString('zh-CN')} <span className="font-normal text-[var(--wbx-text-muted)]">行</span>
                              </span>
                            </div>
                          ))}
                        </div>
                      </div>

                      <div className="rounded-xl border border-[var(--wbx-border)] bg-[var(--wbx-surface)] overflow-hidden">
                        <div className="px-3.5 py-2 bg-[var(--wbx-surface-subtle)]/70 border-b border-[var(--wbx-border)] flex items-center justify-between">
                          <span className="text-xs font-semibold text-[var(--wbx-text)]">业务底表</span>
                          <span className="text-[11px] text-[var(--wbx-text-muted)] tabular-nums">
                            {sourceSheets.filter(([, c]) => c > 0).length}/{sourceSheets.length} 张有数据
                          </span>
                        </div>
                        <div className="divide-y divide-dashed divide-[var(--wbx-border)]/70 px-3.5 py-1">
                          {sourceSheets.map(([sname, cnt]) => (
                            <div key={sname} className="flex items-center justify-between py-1.5 text-xs">
                              <span className={cnt > 0 ? 'text-[var(--wbx-text-secondary)]' : 'text-[var(--wbx-text-subtle)]'}>
                                {sname}
                              </span>
                              {cnt > 0 ? (
                                <span className="tabular-nums font-semibold text-[var(--wbx-text)]">
                                  {cnt.toLocaleString('zh-CN')} <span className="font-normal text-[var(--wbx-text-muted)]">行</span>
                                </span>
                              ) : (
                                <span className="text-[11px] px-1.5 py-0.5 rounded bg-[var(--wbx-surface-subtle)] text-[var(--wbx-text-subtle)]">
                                  无数据 / 未启用
                                </span>
                              )}
                            </div>
                          ))}
                        </div>
                      </div>
                    </div>
                  )}

                  {/* 核算数据源逐文件实时进度与已落盘清单 */}
                  {(() => {
                    const bkItems = Array.isArray(detailTask.audit_backup_items) ? detailTask.audit_backup_items : [];
                    const hasItems = bkItems.length > 0;
                    const tot = hasItems ? bkItems.length : auditList.length;
                    const done = hasItems ? bkItems.filter(it => it.status === 'done').length : auditList.length;
                    const errCnt = hasItems ? bkItems.filter(it => it.status === 'error').length : 0;
                    const pending = Boolean(detailTask.audit_backups_pending) || bkItems.some(it => it.status === 'running' || it.status === 'pending');
                    if (tot === 0 && !pending) return null;
                    const pct = tot > 0 ? Math.round(((done + errCnt) / tot) * 100) : 0;
                    return (
                      <div className="px-3.5 py-2.5 rounded-xl border border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)]/40 space-y-2">
                        <div className="text-[11.5px] font-semibold text-[var(--wbx-text-secondary)] flex flex-wrap items-center justify-between gap-2">
                          <span className="inline-flex items-center gap-1.5">
                            {pending ? (
                              <Loader2 size={12.5} className="text-blue-600 animate-spin shrink-0" />
                            ) : errCnt > 0 ? (
                              <AlertCircle size={12.5} className="text-amber-600 shrink-0" />
                            ) : (
                              <CheckCircle2 size={12.5} className="text-emerald-600 shrink-0" />
                            )}
                            <span>
                              {pending
                                ? `核算数据源归档中（${done} / ${tot}）`
                                : errCnt > 0
                                  ? `核算数据源归档完成（${done} / ${tot}，${errCnt} 项异常）`
                                  : `核算数据源已全部落盘（${done} / ${tot}）`}
                            </span>
                            {pending && detailTask.audit_backup_current && (() => {
                              const runningIt = bkItems.find(it => it.status === 'running');
                              const extraTip = runningIt?.detail
                                ? `（${runningIt.detail}${runningIt.elapsed_seconds != null ? ` · ${runningIt.elapsed_seconds}s` : ''}）`
                                : runningIt?.elapsed_seconds != null
                                  ? `（已耗时 ${runningIt.elapsed_seconds}s）`
                                  : '';
                              return (
                                <span className="text-[11px] font-normal text-blue-600">
                                  · 正在处理：{detailTask.audit_backup_current}{extraTip}
                                </span>
                              );
                            })()}
                          </span>
                          <span className="text-[11px] font-normal text-[var(--wbx-text-subtle)]">存放于归类目录/核算数据源</span>
                        </div>
                        {tot > 0 && (
                          <div className="w-full h-1.5 rounded-full bg-[var(--wbx-border)]/70 overflow-hidden">
                            <div
                              className={`h-full transition-all duration-300 ${
                                pending ? 'bg-blue-500' : errCnt > 0 ? 'bg-amber-500' : 'bg-emerald-500'
                              }`}
                              style={{ width: `${Math.min(100, Math.max(pending ? 6 : 0, pct))}%` }}
                            />
                          </div>
                        )}
                        <div className="flex flex-wrap gap-1.5">
                          {hasItems
                            ? bkItems.map((it, idx) => {
                                const st = it.status || 'pending';
                                const cls =
                                  st === 'done'
                                    ? 'bg-[var(--wbx-surface)] border-emerald-200 text-[var(--wbx-text-secondary)]'
                                    : st === 'running'
                                      ? 'bg-blue-50/80 border-blue-300 text-blue-700'
                                      : st === 'error'
                                        ? 'bg-rose-50/80 border-rose-300 text-rose-700'
                                        : 'bg-[var(--wbx-surface)]/60 border-[var(--wbx-border)] text-[var(--wbx-text-subtle)]';
                                return (
                                  <span
                                    key={it.key || idx}
                                    title={it.detail || it.filename || it.label}
                                    className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg border text-[11.5px] ${cls}`}
                                  >
                                    {st === 'done' && <CheckCircle2 size={12} className="text-emerald-600 shrink-0" />}
                                    {st === 'running' && <Loader2 size={12} className="text-blue-600 animate-spin shrink-0" />}
                                    {st === 'pending' && <Clock3 size={12} className="text-slate-400 shrink-0" />}
                                    {st === 'error' && <AlertCircle size={12} className="text-rose-600 shrink-0" />}
                                    <span className={st === 'pending' ? 'font-normal' : 'font-medium text-[var(--wbx-text)]'}>
                                      {it.filename || it.label || it.key}
                                    </span>
                                    {st === 'done' && it.total_rows != null && (
                                      <span className="text-[var(--wbx-text-subtle)] tabular-nums">
                                        {it.total_rows.toLocaleString('zh-CN')} 条
                                      </span>
                                    )}
                                    {st === 'done' && it.elapsed_seconds != null && (
                                      <span className="text-[var(--wbx-text-subtle)] tabular-nums">
                                        {it.elapsed_seconds}s
                                      </span>
                                    )}
                                    {st === 'running' && (
                                      <span className="text-[11px] text-blue-600 tabular-nums">
                                        {it.detail || '处理中'}
                                        {it.elapsed_seconds != null ? ` · ${it.elapsed_seconds}s` : ''}
                                      </span>
                                    )}
                                    {st === 'pending' && <span className="text-[11px] text-slate-400">待处理</span>}
                                    {st === 'error' && (
                                      <span className="text-[11px] text-rose-600 max-w-[160px] truncate">
                                        失败{it.detail ? `：${it.detail}` : ''}
                                      </span>
                                    )}
                                  </span>
                                );
                              })
                            : auditList.map((bk, idx) => (
                                <span
                                  key={bk.key || idx}
                                  className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-[var(--wbx-surface)] border border-[var(--wbx-border)] text-[11.5px] text-[var(--wbx-text-secondary)]"
                                >
                                  <CheckCircle2 size={12} className="text-emerald-600 shrink-0" />
                                  <span className="font-medium text-[var(--wbx-text)]">{bk.filename || bk.key}</span>
                                  {bk.total_rows != null && (
                                    <span className="text-[var(--wbx-text-subtle)] tabular-nums">
                                      {bk.total_rows.toLocaleString('zh-CN')} 条
                                    </span>
                                  )}
                                </span>
                              ))}
                        </div>
                      </div>
                    );
                  })()}

                  <div className="p-3 rounded-xl border border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)]/50 flex flex-wrap items-center justify-between gap-2">
                    <div className="text-xs text-[var(--wbx-text-muted)] truncate max-w-[360px]" title={detailTask.output_dir || ''}>
                      归类目录：{detailTask.output_dir || `全职核算/淘宝闪购/${detailTask.city}/${detailTask.month}`}
                    </div>
                    <div className="flex items-center gap-2 shrink-0">
                      {detailTask.status === 'completed' && (
                        <>
                          <button
                            type="button"
                            onClick={() => void handleOpenDir(detailTask)}
                            className="h-8 px-3 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface)] text-xs font-medium text-[var(--wbx-text-secondary)] inline-flex items-center gap-1.5 hover:bg-[var(--wbx-surface-subtle)]"
                          >
                            <FolderOpen size={13} />
                            <span>打开目录</span>
                          </button>
                          <button
                            type="button"
                            onClick={() => void handleDownload(detailTask)}
                            className="h-8 px-3.5 rounded-lg bg-[var(--wbx-primary)] text-white text-xs font-medium inline-flex items-center gap-1.5"
                          >
                            <Download size={13} />
                            <span>下载工资表</span>
                          </button>
                        </>
                      )}
                    </div>
                  </div>
                </div>
                );
              })()}

              {detailTab === 'exclude' && (
                <div className="space-y-4">
                  <div className="p-4 rounded-xl border border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)]/60 space-y-3">
                    <div className="text-xs font-semibold text-[var(--wbx-text)]">
                      对已生成的全职工资表执行问题单剔除
                    </div>
                    <p className="text-xs text-[var(--wbx-text-muted)] leading-relaxed">
                      上传包含待剔除运单号的 Excel（.xlsx / .xls / .csv），系统将高速改写「问题单」工作表并写入「剔除源头」，其余公式子表原样保留。
                    </p>
                    <input
                      ref={excludeFileRef}
                      type="file"
                      accept=".xlsx,.xls,.csv"
                      className="hidden"
                      onChange={e => {
                        const f = e.target.files?.[0];
                        if (f) void handleExcludeProblems(detailTask, f);
                      }}
                    />
                    <button
                      type="button"
                      disabled={excluding || detailTask.status !== 'completed'}
                      onClick={() => excludeFileRef.current?.click()}
                      className="h-8 px-3.5 rounded-lg bg-[var(--wbx-primary)] text-white text-xs font-medium inline-flex items-center gap-1.5 disabled:opacity-45"
                    >
                      {excluding ? <Loader2 size={13} className="animate-spin" /> : <Scissors size={13} />}
                      <span>{detailTask.status === 'completed' ? '上传剔除名单并执行' : '需核算完成后才可执行剔除'}</span>
                    </button>
                  </div>

                  {(detailTask.problem_exclude_history || []).length > 0 && (
                    <div className="space-y-2">
                      <div className="text-xs font-semibold text-[var(--wbx-text)]">历史剔除记录</div>
                      {(detailTask.problem_exclude_history || []).map((rec, i) => (
                        <div key={i} className="p-3 rounded-xl border border-[var(--wbx-border)] bg-[var(--wbx-surface)] text-xs space-y-1">
                          <div className="flex items-center justify-between">
                            <span className="font-medium text-emerald-700">{rec.summary}</span>
                            <span className="text-[11px] text-[var(--wbx-text-muted)] tabular-nums">{formatDateTime(rec.time)}</span>
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              )}

              {detailTab === 'live-refresh' && (() => {
                const liveRuns = detailTask.live_refresh_runs || [];
                const activeLiveRun = liveRuns.find(r => r.status === 'running') || null;
                const isLiveBusy = Boolean(activeLiveRun) || refreshingLive;
                const liveElapsedSec = activeLiveRun
                  ? activeLiveRun.started_ts
                    ? Math.max(activeLiveRun.elapsed_seconds || 0, (liveClockNow / 1000) - activeLiveRun.started_ts)
                    : (activeLiveRun.elapsed_seconds || 0)
                  : 0;
                const targetLabelMap = new Map(LIVE_REFRESH_OPTIONS.map(o => [o.key, o.label]));

                return (
                  <div className="space-y-4">
                    {/* 顶部数据源勾选与触发控制区 */}
                    <div className="p-4 rounded-xl border border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)]/55 space-y-3">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div>
                          <div className="text-xs font-semibold text-[var(--wbx-text)]">
                            一键刷新实时数据（4 路并行拉取）
                          </div>
                          <p className="text-[11px] text-[var(--wbx-text-muted)] mt-0.5">
                            仅原位替换勾选的实时底表并更新当日 MMDD 后缀与公式引用；手工列与已导入薪资方案 100% 保留，刷新前自动备份。
                          </p>
                        </div>
                        <button
                          type="button"
                          disabled={isLiveBusy || detailTask.status !== 'completed' || !liveRefreshTargets.length}
                          onClick={() => void handleStartLiveRefresh(detailTask)}
                          className="h-8 px-3.5 rounded-lg bg-[var(--wbx-primary-solid)] hover:bg-[var(--wbx-primary-solid-hover)] text-white text-xs font-semibold inline-flex items-center gap-1.5 transition cursor-pointer disabled:opacity-45 whitespace-nowrap"
                        >
                          {isLiveBusy ? (
                            <Loader2 size={13} className="animate-spin" />
                          ) : (
                            <RefreshCw size={13} />
                          )}
                          <span>
                            {detailTask.status !== 'completed'
                              ? '需核算完成后刷新'
                              : isLiveBusy
                                ? '后台刷新执行中…'
                                : '开始刷新'}
                          </span>
                        </button>
                      </div>

                      <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                        {LIVE_REFRESH_OPTIONS.map(opt => {
                          const checked = liveRefreshTargets.includes(opt.key);
                          return (
                            <label
                              key={opt.key}
                              className={`flex items-start gap-2.5 p-2.5 rounded-xl border transition ${
                                isLiveBusy ? 'opacity-70 cursor-not-allowed' : 'cursor-pointer'
                              } ${
                                checked
                                  ? 'border-[var(--wbx-primary-border)] bg-[var(--wbx-surface)] shadow-[0_1px_2px_rgba(15,23,42,0.03)]'
                                  : 'border-[var(--wbx-border)] bg-[var(--wbx-surface)]/50 hover:bg-[var(--wbx-surface)]'
                              }`}
                            >
                              <input
                                type="checkbox"
                                checked={checked}
                                disabled={isLiveBusy}
                                onChange={() =>
                                  setLiveRefreshTargets(prev =>
                                    checked ? prev.filter(k => k !== opt.key) : [...prev, opt.key],
                                  )
                                }
                                className="mt-0.5 accent-[var(--wbx-primary)] h-3.5 w-3.5"
                              />
                              <div className="min-w-0">
                                <div className="text-xs font-medium text-[var(--wbx-text)]">{opt.label}</div>
                                <div className="text-[11px] text-[var(--wbx-text-muted)] mt-0.5">{opt.desc}</div>
                              </div>
                            </label>
                          );
                        })}
                      </div>
                    </div>

                    {/* 实时进度条（执行中置顶展示） */}
                    {activeLiveRun && (
                      <div className="p-3.5 rounded-xl border border-[var(--wbx-primary-border)] bg-[var(--wbx-primary-soft)]/60 space-y-2" role="status" aria-live="polite">
                        <div className="flex items-center justify-between gap-2 text-xs">
                          <span className="inline-flex items-center gap-2 font-semibold text-[var(--wbx-primary)] min-w-0">
                            <Loader2 size={14} className="animate-spin shrink-0" />
                            <span className="truncate">{activeLiveRun.stage || '正在并行拉取实时数据…'}</span>
                          </span>
                          <span className="tabular-nums text-[11.5px] font-medium text-[var(--wbx-text-secondary)] shrink-0">
                            {Math.round(activeLiveRun.progress || 0)}% · 已用时 {formatDuration(liveElapsedSec)}
                          </span>
                        </div>
                        <div className="h-1.5 rounded-full bg-[var(--wbx-surface)] overflow-hidden">
                          <div
                            className="h-full rounded-full bg-[var(--wbx-primary-solid)] transition-all duration-300"
                            style={{ width: `${Math.max(4, Math.min(100, activeLiveRun.progress || 0))}%` }}
                          />
                        </div>
                      </div>
                    )}

                    {/* 刷新执行记录列表（含阶段耗时与实时日志流） */}
                    <div className="space-y-3">
                      <div className="flex items-center justify-between">
                        <span className="text-xs font-semibold text-[var(--wbx-text)]">
                          实时刷新执行记录（共 {liveRuns.length} 次）
                        </span>
                      </div>

                      {liveRuns.length > 0 ? (
                        <div className="space-y-3">
                          {liveRuns.map((run, idx) => {
                            const runNo = liveRuns.length - idx;
                            const isRunActive = run.status === 'running';
                            const runElapsed = isRunActive
                              ? liveElapsedSec
                              : (run.result?.timing?.total_seconds ?? run.elapsed_seconds ?? 0);
                            const timing = run.result?.timing;
                            const abn = run.result?.abnormal_summary;
                            const sheetEntries = Object.entries(run.result?.refreshed_sheets || {});
                            const logs = run.logs || [];

                            return (
                              <section
                                key={run.id || idx}
                                className="rounded-xl border border-[var(--wbx-border)] bg-[var(--wbx-surface)] overflow-hidden"
                              >
                                <header className="px-3.5 py-2.5 border-b border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)]/55 flex flex-wrap items-center justify-between gap-2">
                                  <div className="flex flex-wrap items-center gap-2">
                                    <span
                                      className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-medium ${
                                        run.status === 'completed'
                                          ? 'bg-emerald-50 text-emerald-700 border border-emerald-200'
                                          : run.status === 'error'
                                            ? 'bg-rose-50 text-rose-700 border border-rose-200'
                                            : 'bg-sky-50 text-sky-700 border border-sky-200'
                                      }`}
                                    >
                                      {isRunActive && <Loader2 size={11} className="animate-spin" />}
                                      <span>
                                        {run.status === 'completed'
                                          ? '已完成'
                                          : run.status === 'error'
                                            ? '失败'
                                            : `执行中 ${Math.round(run.progress || 0)}%`}
                                      </span>
                                    </span>
                                    <strong className="text-xs text-[var(--wbx-text)]">第 {runNo} 次实时刷新</strong>
                                    <div className="flex flex-wrap gap-1">
                                      {(run.targets || []).map(t => (
                                        <span
                                          key={t}
                                          className="px-1.5 py-0.5 rounded text-[10.5px] bg-[var(--wbx-surface)] border border-[var(--wbx-border)] text-[var(--wbx-text-secondary)]"
                                        >
                                          {targetLabelMap.get(t) || t}
                                        </span>
                                      ))}
                                    </div>
                                  </div>
                                  <div className="flex items-center gap-3 text-[11px] text-[var(--wbx-text-muted)] tabular-nums">
                                    {run.created_at && <span>开始 {formatDateTime(run.created_at)}</span>}
                                    <span className="font-medium text-[var(--wbx-text-secondary)]">
                                      耗时 {formatDuration(runElapsed)}
                                    </span>
                                  </div>
                                </header>

                                <div className="p-3.5 space-y-3">
                                  {run.status === 'error' && run.message && (
                                    <div
                                      role="alert"
                                      className="p-2.5 rounded-lg bg-rose-50 border border-rose-200 text-xs text-rose-700 flex items-start gap-2"
                                    >
                                      <AlertTriangle size={14} className="shrink-0 mt-0.5" />
                                      <span className="break-all">{run.message}</span>
                                    </div>
                                  )}

                                  {run.status === 'completed' && run.result && (
                                    <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
                                      <div className="p-2.5 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)]/50">
                                        <div className="text-[10.5px] text-[var(--wbx-text-muted)]">日期后缀 / 底表</div>
                                        <div className="text-xs font-semibold text-[var(--wbx-text)] tabular-nums mt-0.5">
                                          {run.result.date_suffix || '—'} · {sheetEntries.length} 张
                                        </div>
                                      </div>
                                      <div className="p-2.5 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)]/50">
                                        <div className="text-[10.5px] text-[var(--wbx-text-muted)]">并行拉取耗时</div>
                                        <div className="text-xs font-semibold text-[var(--wbx-text)] tabular-nums mt-0.5">
                                          {formatDuration(timing?.fetch_seconds)}
                                        </div>
                                      </div>
                                      <div className="p-2.5 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)]/50">
                                        <div className="text-[10.5px] text-[var(--wbx-text-muted)]">回写 / 总耗时</div>
                                        <div className="text-xs font-semibold text-[var(--wbx-text)] tabular-nums mt-0.5">
                                          {formatDuration(timing?.write_seconds)} / {formatDuration(timing?.total_seconds)}
                                        </div>
                                      </div>
                                      <div className="p-2.5 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)]/50">
                                        <div className="text-[10.5px] text-[var(--wbx-text-muted)]">异常/离职更新</div>
                                        <div className="text-xs font-semibold text-[var(--wbx-text)] tabular-nums mt-0.5">
                                          {abn ? `${abn.updated_rows ?? 0} 行 (预警 ${abn.counts?.abnormal_no_exit ?? 0})` : '未涉及'}
                                        </div>
                                      </div>
                                    </div>
                                  )}

                                  {/* 实时日志打印区 */}
                                  <div className="rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)]/70 p-2.5 max-h-56 overflow-y-auto font-mono text-[11px] space-y-1">
                                    {logs.length > 0 ? (
                                      logs.map((entry, lIdx) => {
                                        const lvl = String(entry.level || 'INFO').toUpperCase();
                                        const lvlClass =
                                          lvl === 'ERROR'
                                            ? 'text-rose-600 font-semibold'
                                            : lvl === 'WARN'
                                              ? 'text-amber-600 font-medium'
                                              : lvl === 'SUCCESS'
                                                ? 'text-emerald-700 font-medium'
                                                : 'text-[var(--wbx-text-secondary)]';
                                        return (
                                          <div key={lIdx} className="flex items-start gap-2 leading-relaxed">
                                            <span className="text-[var(--wbx-text-subtle)] shrink-0 tabular-nums">
                                              {entry.time || '--:--:--'}
                                            </span>
                                            <span className={`${lvlClass} break-all`}>{entry.text || ''}</span>
                                          </div>
                                        );
                                      })
                                    ) : (
                                      <div className="text-[var(--wbx-text-muted)]">等待日志输出…</div>
                                    )}
                                  </div>
                                </div>
                              </section>
                            );
                          })}
                        </div>
                      ) : (
                        <div className="p-6 rounded-xl border border-dashed border-[var(--wbx-border)] text-center text-xs text-[var(--wbx-text-muted)]">
                          暂无实时刷新记录，请在上方勾选数据源并点击「开始刷新」。
                        </div>
                      )}
                    </div>
                  </div>
                );
              })()}
            </div>
          </WorkbenchDrawer>
        );
      })()}

      {/* 彻底删除二次确认弹窗（1:1 对齐兼职） */}
      {deleteTargets.length > 0 && createPortal(
        <div
          className="fixed inset-0 z-[1050] bg-black/35 flex items-center justify-center p-4"
          onClick={() => setDeleteTargets([])}
        >
          <div
            className="w-full max-w-md rounded-2xl bg-[var(--wbx-surface)] border border-[var(--wbx-border)] shadow-xl overflow-hidden"
            onClick={e => e.stopPropagation()}
          >
            <div className="p-5 space-y-3">
              <div className="flex items-start gap-3">
                <span className="h-9 w-9 rounded-xl bg-rose-50 text-rose-600 inline-flex items-center justify-center shrink-0">
                  <Trash2 size={18} />
                </span>
                <div>
                  <h3 className="text-sm font-semibold text-[var(--wbx-text)]">
                    确认彻底删除 {deleteTargets.length} 条全职核算记录？
                  </h3>
                  <p className="text-xs text-[var(--wbx-text-muted)] mt-1 leading-relaxed">
                    彻底删除后任务记录无法恢复（不影响同目录下其他批次的工资表）。
                  </p>
                </div>
              </div>

              <label className="flex items-center gap-2 text-xs text-[var(--wbx-text-secondary)] cursor-pointer select-none pt-1">
                <input
                  type="checkbox"
                  checked={deleteFilesFlag}
                  onChange={e => setDeleteFilesFlag(e.target.checked)}
                  className="accent-rose-600 h-3.5 w-3.5"
                />
                <span>同时删除本地已生成的全职工资表文件</span>
              </label>
            </div>
            <div className="px-5 py-3 border-t border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)] flex items-center justify-end gap-2">
              <button
                type="button"
                onClick={() => setDeleteTargets([])}
                className="h-8 px-3.5 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface)] text-xs text-[var(--wbx-text-secondary)]"
              >
                取消
              </button>
              <button
                type="button"
                onClick={() => void confirmPermanentDelete()}
                className="h-8 px-3.5 rounded-lg bg-rose-600 hover:bg-rose-700 text-white text-xs font-medium"
              >
                确认彻底删除
              </button>
            </div>
          </div>
        </div>,
        document.body,
      )}

      {/* 全职模板管理弹窗 */}
      {templateModalOpen && createPortal(
        <div
          className="fixed inset-0 z-[1000] bg-black/35 flex items-center justify-center p-4"
          onClick={() => setTemplateModalOpen(false)}
        >
          <div
            className="w-full max-w-3xl max-h-[85vh] rounded-2xl bg-[var(--wbx-surface)] border border-[var(--wbx-border)] shadow-xl flex flex-col overflow-hidden"
            onClick={e => e.stopPropagation()}
          >
            <div className="px-5 py-3.5 border-b border-[var(--wbx-border)] flex items-center justify-between">
              <div className="flex items-center gap-2">
                <FolderOpen size={16} className="text-[var(--wbx-primary)]" />
                <h3 className="text-sm font-semibold text-[var(--wbx-text)]">全职薪资表模板管理</h3>
              </div>
              <button
                type="button"
                onClick={() => setTemplateModalOpen(false)}
                className="h-7 w-7 rounded-lg hover:bg-[var(--wbx-surface-subtle)] inline-flex items-center justify-center text-[var(--wbx-text-muted)]"
              >
                <X size={16} />
              </button>
            </div>

            <div className="px-5 py-3 border-b border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)] flex flex-wrap items-center gap-2">
              <input
                type="text"
                value={uploadCity}
                onChange={e => setUploadCity(e.target.value)}
                placeholder="输入城市名（如：宁波）"
                className="h-8 px-3 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface)] text-xs w-44 focus:outline-none focus:border-[var(--wbx-primary)]"
              />
              <input
                ref={fileInputRef}
                type="file"
                accept=".xlsx"
                className="hidden"
                onChange={e => {
                  const f = e.target.files?.[0];
                  if (f) void handleUploadTemplate(f);
                }}
              />
              <button
                type="button"
                disabled={uploadingTpl}
                onClick={() => fileInputRef.current?.click()}
                className="h-8 px-3 rounded-lg bg-[var(--wbx-primary)] text-white text-xs font-medium inline-flex items-center gap-1.5 disabled:opacity-50"
              >
                {uploadingTpl ? <Loader2 size={13} className="animate-spin" /> : <Upload size={13} />}
                <span>上传 / 替换城市全职模板</span>
              </button>
              <span className="text-[11px] text-[var(--wbx-text-muted)]">
                上传后自动识别模板内底表与内置公式列，无需手动配置字段映射
              </span>
            </div>

            <div className="flex-1 overflow-y-auto p-5 space-y-2.5">
              {templates.map(tpl => (
                <div
                  key={tpl.filename}
                  className="p-3.5 rounded-xl border border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)]/50 space-y-2"
                >
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-2">
                      <span className="font-semibold text-xs text-[var(--wbx-text)]">{tpl.city}</span>
                      <span className="text-[11px] text-[var(--wbx-text-muted)]">{tpl.filename}</span>
                      <span className="text-[10.5px] px-1.5 py-0.5 rounded bg-[var(--wbx-surface)] border border-[var(--wbx-border)] text-[var(--wbx-text-secondary)]">
                        {tpl.sheet_count ?? 0} 个工作表
                      </span>
                      {tpl.uses_all_city_send && (
                        <span className="text-[10.5px] px-1.5 py-0.5 rounded bg-sky-50 border border-sky-200 text-sky-700">
                          全城送订单 + 运单距离
                        </span>
                      )}
                    </div>
                    <div className="flex items-center gap-1.5">
                      <a
                        href={`/api/fulltime/templates/${encodeURIComponent(tpl.filename)}/download`}
                        className="h-7 px-2.5 rounded-md border border-[var(--wbx-border)] bg-[var(--wbx-surface)] text-xs text-[var(--wbx-text-secondary)] inline-flex items-center gap-1 hover:bg-[var(--wbx-surface-subtle)]"
                      >
                        <Download size={12} />
                        <span>下载</span>
                      </a>
                      <button
                        type="button"
                        onClick={() => void handleDeleteTemplate(tpl.filename)}
                        className="h-7 w-7 rounded-md border border-transparent hover:border-rose-200 hover:bg-rose-50 text-[var(--wbx-text-muted)] hover:text-rose-600 inline-flex items-center justify-center"
                        title="删除此模板"
                      >
                        <Trash2 size={13} />
                      </button>
                    </div>
                  </div>
                  <div className="flex flex-wrap gap-1">
                    {(tpl.required_datasets || []).map(ds => (
                      <span
                        key={ds}
                        className="px-1.5 py-0.5 rounded text-[10.5px] bg-[var(--wbx-surface)] border border-[var(--wbx-border)] text-[var(--wbx-text-muted)]"
                      >
                        {DATASET_CN[ds] || ds}
                      </span>
                    ))}
                  </div>
                </div>
              ))}
            </div>
          </div>
        </div>,
        document.body,
      )}

      {/* 隐藏的薪资方案文件选择器 */}
      <input
        ref={inlineExcludeInputRef}
        type="file"
        accept=".xlsx,.xls"
        className="hidden"
        onChange={e => {
          const f = e.target.files?.[0];
          const t = pendingExcludeTaskRef.current;
          if (f && t) void handleExcludeProblems(t, f);
        }}
      />
      <input
        ref={planFileInputRef}
        type="file"
        accept=".xlsx,.xls,.csv"
        className="hidden"
        onChange={e => {
          const f = e.target.files?.[0];
          if (f && planImportTask) void handleImportSalaryPlan(planImportTask, f);
        }}
      />

      {/* 上传本地已编辑工资表刷新实时数据弹窗 */}
      {uploadRefreshOpen && createPortal(
        <div
          className="fixed inset-0 z-[1000] bg-black/35 flex items-center justify-center p-4"
          onClick={() => !uploadingRefresh && setUploadRefreshOpen(false)}
        >
          <div
            className="w-full max-w-md rounded-2xl bg-[var(--wbx-surface)] border border-[var(--wbx-border)] shadow-xl overflow-hidden"
            onClick={e => e.stopPropagation()}
          >
            <div className="px-5 py-3.5 border-b border-[var(--wbx-border)] flex items-center justify-between">
              <div className="flex items-center gap-2">
                <Upload size={15} className="text-[var(--wbx-primary)]" />
                <h3 className="text-sm font-semibold text-[var(--wbx-text)]">上传本地工资表刷新实时数据</h3>
              </div>
              <button
                type="button"
                disabled={uploadingRefresh}
                onClick={() => setUploadRefreshOpen(false)}
                className="h-7 w-7 rounded-lg hover:bg-[var(--wbx-surface-subtle)] inline-flex items-center justify-center text-[var(--wbx-text-muted)]"
              >
                <X size={16} />
              </button>
            </div>
            <div className="p-5 space-y-3">
              <div className="space-y-1">
                <label className="text-[11px] font-medium text-[var(--wbx-text-muted)]">
                  本地已编辑的全职工资表（.xlsx，选择后自动识别城市与月份）
                </label>
                <input
                  ref={uploadRefreshFileRef}
                  type="file"
                  accept=".xlsx"
                  className="hidden"
                  onChange={e => {
                    const f = e.target.files?.[0] || null;
                    setUploadRefreshFile(f);
                    if (f) {
                      const inferred = inferCityAndMonthFromFilename(f.name, readyCities, recentMonths.slice(0, 12));
                      if (inferred.city) setUploadRefreshCity(inferred.city);
                      if (inferred.month) setUploadRefreshMonth(inferred.month);
                    }
                  }}
                />
                <button
                  type="button"
                  disabled={uploadingRefresh}
                  onClick={() => uploadRefreshFileRef.current?.click()}
                  className="w-full h-9 px-3 rounded-lg border border-dashed border-[var(--wbx-border-strong)] bg-[var(--wbx-surface-subtle)]/50 hover:bg-[var(--wbx-surface-subtle)] text-xs text-[var(--wbx-text-secondary)] flex items-center justify-between gap-2"
                >
                  <span className="truncate">
                    {uploadRefreshFile ? uploadRefreshFile.name : '点击选择本地 .xlsx 工资表...'}
                  </span>
                  <Upload size={13} className="shrink-0 text-[var(--wbx-text-muted)]" />
                </button>
              </div>

              <div className="grid grid-cols-2 gap-2.5">
                <div className="space-y-1">
                  <label className="text-[11px] font-medium text-[var(--wbx-text-muted)] flex items-center justify-between">
                    <span>城市</span>
                    {uploadRefreshFile && (
                      <span className="text-[10px] text-emerald-700 font-normal">自动识别</span>
                    )}
                  </label>
                  <select
                    value={uploadRefreshCity}
                    disabled={uploadingRefresh}
                    onChange={e => setUploadRefreshCity(e.target.value)}
                    className="w-full h-8 px-2.5 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface)] text-xs"
                  >
                    {readyCities.map(c => (
                      <option key={c} value={c}>{c}</option>
                    ))}
                  </select>
                </div>
                <div className="space-y-1">
                  <label className="text-[11px] font-medium text-[var(--wbx-text-muted)] flex items-center justify-between">
                    <span>结算月份</span>
                    {uploadRefreshFile && (
                      <span className="text-[10px] text-emerald-700 font-normal">自动识别</span>
                    )}
                  </label>
                  <select
                    value={uploadRefreshMonth}
                    disabled={uploadingRefresh}
                    onChange={e => setUploadRefreshMonth(e.target.value)}
                    className="w-full h-8 px-2.5 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface)] text-xs tabular-nums"
                  >
                    {recentMonths.slice(0, 12).map(m => (
                      <option key={m} value={m}>{m}</option>
                    ))}
                  </select>
                </div>
              </div>

              <div className="space-y-1.5">
                <div className="text-[11px] font-medium text-[var(--wbx-text-muted)]">勾选需刷新的实时项</div>
                {LIVE_REFRESH_OPTIONS.map(opt => {
                  const checked = uploadRefreshTargets.includes(opt.key);
                  return (
                    <label
                      key={opt.key}
                      className="flex items-center gap-2 px-2.5 py-2 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)]/40 cursor-pointer text-xs"
                    >
                      <input
                        type="checkbox"
                        checked={checked}
                        disabled={uploadingRefresh}
                        onChange={() =>
                          setUploadRefreshTargets(prev =>
                            checked ? prev.filter(k => k !== opt.key) : [...prev, opt.key],
                          )
                        }
                        className="accent-[var(--wbx-primary)] h-3.5 w-3.5"
                      />
                      <span className="font-medium text-[var(--wbx-text)]">{opt.label}</span>
                    </label>
                  );
                })}
              </div>
            </div>
            <div className="px-5 py-3 border-t border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)]/50 flex items-center justify-end gap-2">
              <button
                type="button"
                disabled={uploadingRefresh}
                onClick={() => setUploadRefreshOpen(false)}
                className="h-8 px-3 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface)] text-xs text-[var(--wbx-text-secondary)]"
              >
                取消
              </button>
              <button
                type="button"
                disabled={uploadingRefresh || !uploadRefreshFile || !uploadRefreshTargets.length}
                onClick={() => void handleConfirmUploadLiveRefresh()}
                className="h-8 px-3.5 rounded-lg bg-[var(--wbx-primary)] text-white text-xs font-medium inline-flex items-center gap-1.5 disabled:opacity-50"
              >
                {uploadingRefresh ? <Loader2 size={13} className="animate-spin" /> : <RefreshCw size={13} />}
                <span>{uploadingRefresh ? '正在刷新并生成...' : '刷新并下载'}</span>
              </button>
            </div>
          </div>
        </div>,
        document.body,
      )}
    </div>
  );
}
