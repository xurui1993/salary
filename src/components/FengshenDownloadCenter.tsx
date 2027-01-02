import {getCityStations, useStationDirectory} from '../lib/useStationDirectory';
import {CityStationCount} from './CityStationCount';
import { recoverySummary } from '../lib/downloadCenterLogic';
import { readDownloadResponse, saveDownloadBlob, downloadOutput, downloadErrorMessage } from '../lib/outputDownload';
import { isBaize, isPayoutPlatform, isXiaoxiang, isRiderArchive, isGlobalDataset, datasetGroup,isMerchant,isMerchantSnapshot,toggleDownloadDataset,isMdr } from '../lib/downloadCenterLogic';
import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { AlertCircle, Calendar, CheckCircle2, CloudDownload, Download, FileSpreadsheet, KeyRound, Loader2, Plus, RefreshCw, Square, X, XCircle, Pencil, Trash2, AlertTriangle, UsersRound, Building2, History, ArrowUpRight, Compass, Layers, Radar } from 'lucide-react';
import { DownloadAccountPanel } from './DownloadAccountPanel';
import type { FengshenAuthStatus } from './FengshenLoginModal';
import { itemKey, newRequestId, phaseLabel, recoverable, retainAttempt, selectionKey, isAbnormalRiders } from '../lib/downloadCenterLogic';
import type { CreateSelection, DownloadUser, ItemSelection, Recovery, RequestAttempt } from '../lib/downloadCenterLogic';
import { WorkbenchDrawer } from './WorkbenchDrawer';
import { filterHighValueLogs, formatDurationCompact } from '../lib/logNoiseFilter';
import { DownloadRecords } from './DownloadRecords';
import type { DownloadReviewSummaryData } from './DownloadReviewSummary';
import { ReportBuilder } from './ReportBuilder';
import { isAuthPreflightCancelledError } from '../lib/authPreflight';
import { IssueRuleEditor } from './IssueRuleEditor';
import type { TaskReturnTarget } from '../lib/taskWorkflow';
import { buildTaskListFingerprint, computeAdaptivePollDelay } from '../lib/perfUtils';
import {
  buildGenerateBatchPayloads,
  type FollowupMode,
  buildUnifiedSubmissionPayloads,
  deriveSelectedMonthsFromRange,
  isWithinOrderWindow,
  mergeAvailableReports,
  type ReportDefinition,
} from '../lib/reportBuilder';
import { isGenerator, inferTaskKind, registerGeneratorIds } from '../lib/taskCatalog';
import { systemShortLabel } from '../lib/platformCatalog';
import {
  computeDynamicScopeRequirements,
  DOWNLOAD_PLATFORMS,
  groupDatasetsByPlatform,
  inferDatasetPlatform,
  moduleAcceptsDataset,
  toggleCrossPlatformDataset,
  type DownloadPlatform,
  type RecordModule,
} from '../lib/downloadModules';
import { WorkbenchDatePicker } from './WorkbenchDatePicker';
import { HoverDetailCard } from './HoverDetailCard';
import {
  buildExecutionRailSummary,
  buildMultiMonthRunRanges,
  buildRecentMonths,
  computeBillingPeriodRange,
  computeDateRangeSpanDays,
  computeLighthousePeriodRange,
  computeMonthSelectionRange,
  getDatasetCardMeta,
  getPlatformCardBadge,
  getStageHeaderMeta,
  resolveDefaultSingleMonthRange,
  resolveYesterdayDate,
  selectSingleMonth,
  sortCitiesWithLanorangeFirst,
  SYSTEM_META,
  type BillingPeriodPreset,
} from '../lib/workbench';
import { usePlatformAuthSnapshot } from '../lib/demoMode';
import {
  resolveDatasetCardCopy,
  resolveSubmoduleLabel,
  useGlobalWorkbenchConfig,
} from '../lib/workbenchConfig';

interface DownloadOptions {
  generators?: ReportDefinition[];
  cities: { name: string; id: string; disabled?: boolean; note?: string }[];
  cities_source?: 'fengshen' | 'config';
  cities_updated_at?: string;
  mdr_cities?: { name: string; id: string; project_codes?: string[]; project_names?: string[]; disabled?: boolean; note?: string }[];
  mdr_cities_source?: 'lanorange_mdr' | 'fallback';
  mdr_projects?: { code: string; name: string }[];
  mdr_allowed_projects?: string[];
  datasets: { id: string; label: string; group?: string; scope?: string }[];
  timezone: string;
  order_window_days: number;
  problem_window_days?: number;
  archive_root?: string;
  archive_naming_version?: string | number;
}

interface DownloadFile {
  artifact_role?: 'summary';
  id: string;
  name: string;
  city: string;
  dataset: string;
  start: string;
  end: string;
  bytes: number;
}

interface DownloadItem extends ItemSelection {
  status: string; error?: string; phase?: string; phase_since?: string;
  failure_phase?: string; submission_state?: 'not_submitted' | 'submitted' | 'unknown'; recovery?: Recovery;
}
const ORDER_TIMING_LABELS: Record<string, string> = {
  platform_poll_wait_seconds: '等待平台生成（轮询间隔）', source_download_seconds: '下载原始文件',
  source_read_seconds: '读取原始文件', source_validate_seconds: '校验来源资料',
  cache_read_seconds: '读取历史缓存', cache_write_seconds: '保存历史缓存',
  spool_write_seconds: '写入预处理资料', spool_read_seconds: '读取预处理资料',
  merge_seconds: '合并与重复检查', penalty_clean_seconds: '整理奖惩数据',
  classification_seconds: '问题单分类', summary_seconds: '生成问题单汇总',
  finalize_seconds: '本地汇总处理', csv_write_seconds: '写入结果文件',
};

interface PerformanceReport {
  order_pipelines?: {collection_seconds?: number; parser_seconds?: number; finalize_seconds?: number; timings?: Record<string, number>}[];
  elapsed_seconds?: number; total_seconds?: number; queued_seconds?: number; summary_seconds?: number;
  sampled_process_peak_rss_bytes?: number;
  stages?: Record<string, {seconds: number; calls: number}>;
  source_cache?: {hits: number; misses: number; retained_bytes: number; spill_files?: number; spill_bytes?: number};
  scheduler?: {collection_released_before_local_work: boolean; local_queue_seconds: number};
  generators?: {name: string; scope?: {city: string; month: string}; elapsed_seconds: number; stages: Record<string, {seconds: number; calls: number}>}[];
}
interface DownloadRun {
  performance?: PerformanceReport;
  lanorange_months?: string[];
  refresh_history?: boolean;
  waybill_all_city_send?: boolean;
  include_separation?: boolean;
  exclude_separation?: boolean;
  xiaoxiang_all_dates?: boolean;
  invitation_all_months?: boolean;
  order_progress?: { batches?: number; batch?: number; obtained?: number; downloaded?: number; processed?: number;
    cached_days?: number; download_bytes?: number; processed_rows?: number; elapsed_seconds?: number; stage?: string };
  summary_progress?: { stage?: 'merging' | 'completed' | 'failed'; current?: number; total?: number; city?: string; month?: string };
  id: string;
  status: string;
  created_at: string;
  start: string;
  end: string;
  cities: string[];
  datasets: string[];
  progress: number;
  summary?: string | { total?: number; completed?: number; success?: number; error?: number; cancelled?: number; files?: number };
  error?: string;
  logs?: { time: string; message: string }[];
  items?: DownloadItem[];
  files?: DownloadFile[];
  recovery_of?: string;
  archive_relative_dir?: string;
  archive_code?: string;
  archive_version?: string | number;
  retry_of?: string;
  phase?: string;
  phase_since?: string;
  last_activity_at?: string;
  queue_position?: number;
  queue_wait_reason?: 'local_capacity' | 'collection_busy' | 'queued';
  review_summary?: DownloadReviewSummaryData;
}

interface Props {
  platform?: DownloadPlatform;
  recordModule?: RecordModule;
  taskKind?: 'download' | 'generate';
  activeReportId?: string;
  hideNavigation?: boolean;
  onSelectPlatform?: (platform: DownloadPlatform) => void;
  onSelectReport?: (reportId: string) => void;
  onTaskKindChange?: (kind: 'download' | 'generate') => void;
  onViewChange?: (view: 'create' | 'history') => void;
  onFormLock?: (locked: boolean) => void;
  onNavigateGenerate?: (cities: string[], start: string, end: string) => void;
  prefill?: {
    cities?: string[];
    start?: string;
    end?: string;
    datasets?: string[];
    taskKind?: 'download' | 'generate';
    token?: number;
  } | null;
  embedded?: boolean;
  navigation?: { view: 'create' | 'history'; version: number };
  apiFetch: (url: string, options?: RequestInit) => Promise<Response>;
  workspaceId: string;
  onOpenFengshenLogin?: (accountId?: string) => void;
  onNavigatePayroll?: () => void;
  onAccountChange?: (accountId?: string) => void;
  onActiveCountChange?: (count: number) => void;
  fengshenAuthStatus?: FengshenAuthStatus | null;
  autoJumpTaskCenter?: boolean;
  onAutoJumpTaskCenterChange?: (next: boolean) => void;
  focusTaskId?: string;
  onFocusTaskHandled?: () => void;
  highlightTaskId?: string;
  onHighlightHandled?: () => void;
  returnTarget?: TaskReturnTarget | null;
  onReturnSource?: () => void;
  onTaskSubmitted?: (info: { id: string; name: string; autoJump: boolean }) => void;
  isVisible?: boolean;
}

const API_ROOT = '/api/fengshen-downloads';
const DATE_PATTERN = /^\d{4}-\d{2}-\d{2}$/;
const MDR_ALLOWED_PROJECTS = ['淘宝闪购', '闪购城代', '小象超市', '闪购高校'] as const;

// 预设配置现已全面切换为用户自定义，支持增删改与持久化存储

const DATASET_LABELS: Record<string, string> = {
  invitation_records:'线上拉新',offline_referrals:'线下内推',rider_activity_detail:'骑士活动明细',attendance_detail:'骑手出勤',baize_employees: '天津商翼', rider_daily: '日维度骑手分析（灯塔）', rider_archive: '骑手档案（灯塔）', detail_orders: '配送订单明细（灯塔）', detail_kesu: '配送客诉明细（灯塔）', detail_reviews: '配送评价明细（灯塔）', rider_order_detail: '骑手订单明细（灯塔）', xiaoxiang_attendance_detail: '骑手出勤明细合并（灯塔）', xiaoxiang_activity_site: '平台活动站维度（灯塔）', xiaoxiang_activity_person: '平台活动人维度（灯塔）', delivery_fee: '配送费', penalty: '违规扣款', rider_monthly: '风神账单',
  receive_account: '风神绑定', rider_detail: '骑手详情', rider_info: '骑手信息导出', fraud: '欺诈单', problem: '问题单',
  payment_binding: '支付绑定（生成表）', goods_rent: '物资租用登记',
  salary_plan_binding: '薪资方案绑定',
  abnormal_followup: '异常跟进骑手（生成表）',
  deduction_rebind: '扣款方案换绑情况',
  abnormal_riders: '异常名单（生成表）',
};
const MONTHLY_DATASETS = new Set(['rider_monthly', 'receive_account']);
const SNAPSHOT_DATASETS = new Set(['rider_info', 'goods_rent', 'salary_plan_binding']);
const TERMINAL_STATUSES = new Set(['success', 'succeeded', 'completed', 'complete', 'partial', 'partial_failed', 'partial_failure', 'partially_completed', 'error', 'failed', 'cancelled', 'canceled', 'interrupted', 'aborted']);

function canRecoverDetail(run: DownloadRun | null) {
  return !!run && !run.recovery_of && run.cities?.length === 1
    && !run.items?.some(item => !!item.recovery)
    && ['error', 'partial'].includes(run.status.toLowerCase())
    && !!run.items?.some(item => item.dataset === 'rider_detail' && item.status.toLowerCase() !== 'success');
}

function readAttempt<T>(key: string): RequestAttempt<T> | null {
  try { const value = JSON.parse(sessionStorage.getItem(key) || 'null'); return value?.request_id && value?.payload ? value : null; }
  catch { return null; }
}
function storeAttempt(key: string, value: unknown) {
  try { if (value) sessionStorage.setItem(key, JSON.stringify(value)); else sessionStorage.removeItem(key); } catch {}
}
class DownloadRequestError extends Error {
  constructor(message: string, public status: number) { super(message); }
}

function statusInfo(status: string) {
  const normalized = (status || '').toLowerCase();
  if (['success', 'succeeded', 'completed', 'complete'].includes(normalized)) return { label: '已完成', color: 'text-[var(--wbx-success)] bg-[var(--wbx-success-soft)] border border-[var(--wbx-success-border)]' };
  if (['partial', 'partial_failed', 'partial_failure', 'partially_completed'].includes(normalized)) return { label: '部分完成', color: 'text-[var(--wbx-warn)] bg-[var(--wbx-warn-soft)] border border-[var(--wbx-warn-border)]' };
  if (['waiting_login', 'waiting_for_login', 'login_required', 'waiting_auth'].includes(normalized)) return { label: '等待认证', color: 'text-[var(--wbx-warn)] bg-[var(--wbx-warn-soft)] border border-[var(--wbx-warn-border)]' };
  if (['queued', 'pending', 'waiting'].includes(normalized)) return { label: '排队中', color: 'text-[var(--wbx-text-secondary)] bg-[var(--wbx-surface-muted)] border border-[var(--wbx-border)]' };
  if (['error', 'failed'].includes(normalized)) return { label: '失败', color: 'text-[var(--wbx-danger)] bg-[var(--wbx-danger-soft)] border border-[var(--wbx-danger-border)]' };
  if (['cancelled', 'canceled'].includes(normalized)) return { label: '已取消', color: 'text-[var(--wbx-text-secondary)] bg-[var(--wbx-surface-muted)] border border-[var(--wbx-border)]' };
  if (['interrupted', 'aborted'].includes(normalized)) return { label: '已中断', color: 'text-[var(--wbx-warn)] bg-[var(--wbx-warn-soft)] border border-[var(--wbx-warn-border)]' };
  if (['cancelling', 'canceling'].includes(normalized)) return { label: '正在停止', color: 'text-[var(--wbx-text-secondary)] bg-[var(--wbx-surface-muted)] border border-[var(--wbx-border)]' };
  if (normalized === 'empty' || normalized === 'no_data') return { label: '无记录', color: 'text-[var(--wbx-text-secondary)] bg-[var(--wbx-surface-muted)] border border-[var(--wbx-border)]' };
  return { label: normalized === 'running' || normalized === 'downloading' ? '下载中' : '处理中', color: 'text-[var(--wbx-primary)] bg-[var(--wbx-primary-soft)] border border-[var(--wbx-primary-border)]' };
}

function shanghaiToday() {
  const parts = new Intl.DateTimeFormat('en-US', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit' }).formatToParts(new Date());
  const value = (type: string) => parts.find(part => part.type === type)?.value || '';
  return `${value('year')}-${value('month')}-${value('day')}`;
}

function coveredMonths(start: string, end: string) {
  if (!DATE_PATTERN.test(start) || !DATE_PATTERN.test(end) || start > end) return [];
  const [startYear, startMonth] = start.split('-').map(Number);
  const [endYear, endMonth] = end.split('-').map(Number);
  const first = startYear * 12 + startMonth - 1;
  const last = endYear * 12 + endMonth - 1;
  if (last - first > 1200) return [];
  return Array.from({ length: last - first + 1 }, (_, index) => {
    const month = first + index;
    return `${Math.floor(month / 12)}年${String(month % 12 + 1).padStart(2, '0')}月`;
  });
}

function displayTime(value?: string) {
  if (!value) return '';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false });
}

function formatSize(bytes: number) {
  if (!Number.isFinite(bytes) || bytes < 0) return '';
  return bytes >= 1024 * 1024 ? `${(bytes / (1024 * 1024)).toFixed(1)} MB` : `${Math.max(1, Math.ceil(bytes / 1024))} KB`;
}

function saveBlobToDevice(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename.replace(/[\\/:*?"<>|]/g, '_');
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}

const LiveElapsedLabel = React.memo(function LiveElapsedLabel({ since }: { since?: string }) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    if (!since) return;
    setNow(Date.now());
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [since]);
  if (!since) return null;
  const seconds = Math.max(0, Math.floor((now - new Date(since).getTime()) / 1000));
  if (!Number.isFinite(seconds)) return null;
  const text = seconds < 60 ? `${seconds} 秒` : `${Math.floor(seconds / 60)} 分 ${seconds % 60} 秒`;
  return <> · {text}</>;
});

const KeepAliveHistoryStage = React.memo(
  function KeepAliveHistoryStage({
    active,
    children,
  }: {
    active: boolean;
    children: React.ReactNode;
  }) {
    return <>{children}</>;
  },
  (prev, next) => !prev.active && !next.active,
);

export function FengshenDownloadCenter(props: Props) {
  return <DownloadAccountPanel apiFetch={props.apiFetch} onAccountChange={props.onAccountChange}>{(user, authenticatedFetch) => <AuthorizedDownloadCenter key={user.id} {...props} apiFetch={authenticatedFetch} user={user} />}</DownloadAccountPanel>;
}

function AuthorizedDownloadCenter({ apiFetch, workspaceId, onOpenFengshenLogin, onNavigatePayroll, onActiveCountChange, fengshenAuthStatus, user, embedded, navigation, taskKind = 'download', platform, recordModule, activeReportId, hideNavigation, onSelectPlatform, onSelectReport, onTaskKindChange, onViewChange, onFormLock, onNavigateGenerate, prefill, autoJumpTaskCenter = true, onAutoJumpTaskCenterChange, focusTaskId, onFocusTaskHandled, highlightTaskId, onHighlightHandled, returnTarget, onReturnSource, onTaskSubmitted, isVisible = true }: Props & { user: DownloadUser }) {
  const apiRef = useRef(apiFetch);
  apiRef.current = apiFetch;
  const globalConfig = useGlobalWorkbenchConfig();
  const [options, setOptions] = useState<DownloadOptions | null>(null);
  const [optionsError, setOptionsError] = useState('');
  const [optionsLoading, setOptionsLoading] = useState(false);
  const [optionVersion, setOptionVersion] = useState(0);
  const [cities, setCities] = useState<string[]>([]);
  const [issueRulesOpen, setIssueRulesOpen] = useState(false);
  const authSnapshot = usePlatformAuthSnapshot();
  const [datasets, setDatasets] = useState<string[]>([]);
  const categorySelections = useRef<Record<string, string[]>>({
    download: [],
    payout: [],
    xiaoxiang: [],
  });
  const [payoutAuthStatuses, setPayoutAuthStatuses] = useState<Record<string, any>>({});
  const isGenerateMode = taskKind === 'generate';
  const availableReports = mergeAvailableReports(options?.generators || []).map(report => {
    const resolved = resolveDatasetCardCopy(
      report.id,
      report.label,
      report.description || '',
      globalConfig,
    );
    return {
      ...report,
      label: resolved.title,
      description: resolved.desc,
    };
  });
  const currentReportId =
    activeReportId && availableReports.some(report => report.id === activeReportId)
      ? activeReportId
      : availableReports[0]?.id || 'payment_binding';
  const activeReport =
    availableReports.find(report => report.id === currentReportId) || availableReports[0];
  const selectionScope = isGenerateMode ? `report:${currentReportId}` : (platform || 'download');
  const previousKind = useRef(selectionScope);
  const moduleDataset = (id: string) =>
    platform
      ? moduleAcceptsDataset(id, platform)
      : !isGenerator(id);
  const visibleDatasets = options?.datasets.filter(value => moduleDataset(value.id)) || [];
  const defaultMonthRange = (_forXiaoxiang?: boolean) => {
    return resolveDefaultSingleMonthRange(shanghaiToday());
  };
  const [start, setStart] = useState(() => defaultMonthRange().start);
  const [end, setEnd] = useState(() => defaultMonthRange().end);
  const [refreshHistory, setRefreshHistory] = useState(false);
  const [waybillAllCitySend, setWaybillAllCitySend] = useState(false);
  const [selectedMonths, setSelectedMonths] = useState<string[]>(() => [defaultMonthRange().month]);
  const [lanorangeMonths, setLanorangeMonths] = useState<string[]>(() => [defaultMonthRange().month]);
  const [xiaoxiangAllDates, setXiaoxiangAllDates] = useState(false);
  const [invitationAllMonths, setInvitationAllMonths] = useState(true);
  const [mdrSelectedProjects, setMdrSelectedProjects] = useState<string[]>([]);
  const [includeSeparation, setIncludeSeparation] = useState(false);
  const [excludeSeparation, setExcludeSeparation] = useState(true);
  const [followupMode, setFollowupMode] = useState<FollowupMode>('fulltime');
  const scopeSelections = useRef<Record<string, {cities:string[];start:string;end:string;selectedMonths:string[];includeSeparation:boolean;excludeSeparation:boolean;allDates:boolean;invitationAllMonths?:boolean}>>({});
  const [runs, setRuns] = useState<DownloadRun[]>([]);
  const [cityPickerOpen, setCityPickerOpen] = useState(false);
  const [citySearch, setCitySearch] = useState('');
  const [view, setView] = useState<'create' | 'history'>(navigation?.view || 'create');
  const lastNavVersionRef = useRef(navigation?.version);
  if (navigation && lastNavVersionRef.current !== navigation.version) {
    lastNavVersionRef.current = navigation.version;
    if (view !== navigation.view) {
      setView(navigation.view);
    }
  }

  useEffect(() => {
    if (!prefill || !prefill.token) return;
    const target = selectionScope;
    const prefillMonths =
      prefill.start && prefill.end
        ? deriveSelectedMonthsFromRange(
            prefill.start,
            prefill.end,
            buildRecentMonths(shanghaiToday(), 3),
          )
        : [];
    scopeSelections.current[target] = {
      cities: prefill.cities || cities,
      start: prefill.start || start,
      end: prefill.end || end,
      selectedMonths: prefillMonths,
      includeSeparation,
      excludeSeparation,
      allDates: false,
    };
    setXiaoxiangAllDates(false);
    if (prefill.cities && prefill.cities.length) {
      setCities(prefill.cities);
    }
    if (prefill.datasets && prefill.datasets.length) {
      const prefillGen = prefill.datasets.find(isGenerator);
      if (prefill.taskKind === 'generate' && prefillGen) {
        onSelectReport?.(prefillGen);
      } else {
        setDatasets(prefill.datasets.filter(id => !isGenerator(id) && (!options || options.datasets.some(item => item.id === id))));
      }
    }
    if (prefill.start) setStart(prefill.start);
    if (prefill.end) setEnd(prefill.end);
    if (prefill.start || prefill.end) setSelectedMonths(prefillMonths);
    if (prefill.taskKind && onTaskKindChange) onTaskKindChange(prefill.taskKind);
  }, [prefill?.token]);
  const presetsKey = `download-presets:${user.id}`;
  const [presets, setPresets] = useState<{ name: string; cities: string[]; datasets: string[] }[]>(() => {
    try { const parsed = JSON.parse(localStorage.getItem(presetsKey) || '[]'); return Array.isArray(parsed) ? parsed.filter(item => Array.isArray(item?.cities) && Array.isArray(item?.datasets)) : []; } catch { return []; }
  });
  const [presetInputOpen, setPresetInputOpen] = useState(false);
  const [presetDraft, setPresetDraft] = useState('');

  // 右侧执行核对栏引导平滑定位
  const [pulsingStep, setPulsingStep] = useState<'cities' | 'datasets' | 'period' | null>(null);
  /** 右栏「清空」的二次确认层（复用 WorkbenchDrawer，不用 window.confirm）。 */
  const [clearConfirm, setClearConfirm] = useState(false);
  const scrollToStep = (step: 'cities' | 'datasets' | 'period') => {
    // 步骤 ID 归一（架构 §4.3 改造点 6）：01=选择资料 / 02=城市+账期。
    // 旧 id `step-03-datasets` 保留为兜底，避免历史锚点失效。
    const targetId = step === 'cities' ? 'step-01-cities' : step === 'period' ? 'step-02-period' : 'step-01-datasets';
    const legacyId = step === 'cities' ? 'step-02-cities' : step === 'period' ? 'step-02-dates' : 'step-03-datasets';
    const el = document.getElementById(targetId) || document.getElementById(legacyId);
    if (el) {
      el.scrollIntoView({ behavior: 'smooth', block: 'start' });
      setPulsingStep(step);
      setTimeout(() => setPulsingStep(curr => (curr === step ? null : curr)), 1600);
    }
  };

  const [systemFilter, setSystemFilter] = useState<'all' | 'fengshen' | 'lanorange' | 'lanorange_mdr' | 'baize' | 'xiaoxiang'>('all');
  const [historyFocusId,setHistoryFocusId]=useState('');
  const [submittedTaskInfo, setSubmittedTaskInfo] = useState<{ id: string; name: string } | null>(null);
  useEffect(() => {
    if (focusTaskId) {
      setHistoryFocusId(focusTaskId);
      onFocusTaskHandled?.();
    }
  }, [focusTaskId, onFocusTaskHandled]);

  const notifyTaskCreated = (id: string, name: string, created?: DownloadRun[]) => {
    window.dispatchEvent(
      new CustomEvent('workbench:task-submitted', {
        detail: { id, name, runs: created || [] },
      }),
    );
    if (onTaskSubmitted) {
      onTaskSubmitted({ id, name, autoJump: true });
    } else {
      setHistoryFocusId(id);
      setView('history');
    }
  };

  const lastTaskKey = `download-last-task:${user.id}:${workspaceId}`;
  const [selectedId, setSelectedId] = useState(() => { try { return localStorage.getItem(lastTaskKey) || ''; } catch { return ''; } });
  useEffect(() => { try { if (selectedId) localStorage.setItem(lastTaskKey, selectedId); } catch {} }, [lastTaskKey, selectedId]);
  const selectedIdRef = useRef(selectedId);
  const [selectedRun, setSelectedRun] = useState<DownloadRun | null>(null);
  const [creating, setCreating] = useState(false);
  const creatingRef = useRef(false);
  const createStorageKey = `download-create-attempt:${user.id}`;
  const retryStorageKey = `download-retry-attempt:${user.id}`;
  const createAttempt = useRef(readAttempt<CreateSelection>(createStorageKey));
  const retryAttempt = useRef(readAttempt<{ runId: string; items: ItemSelection[] }>(retryStorageKey));
  const [uncertainCreate, setUncertainCreate] = useState(!!createAttempt.current);
  // 等待平台认证或网络异常不确定态不再锁死全局导航栏，避免用户无法返回或切换其他页面
  useEffect(() => { onFormLock?.(false); }, [onFormLock]);
  const abandonUncertainCreate = useCallback(() => {
    createAttempt.current = null;
    storeAttempt(createStorageKey, null);
    setUncertainCreate(false);
    setRequestError('');
  }, [createStorageKey]);
  useEffect(() => { onViewChange?.(view); }, [view]);
  const [duplicateApproval, setDuplicateApproval] = useState('');
  if (previousKind.current !== selectionScope && !createAttempt.current) {
    const previous = previousKind.current;
    previousKind.current = selectionScope;
    scopeSelections.current[previous] = {
      cities: [...cities],
      start,
      end,
      selectedMonths: [...selectedMonths],
      includeSeparation,
      excludeSeparation,
      allDates: xiaoxiangAllDates,
      invitationAllMonths,
    };
    const savedScope = scopeSelections.current[selectionScope];
    if (savedScope) {
      setCities(savedScope.cities);
      setStart(savedScope.start);
      setEnd(savedScope.end);
      setSelectedMonths(savedScope.selectedMonths);
      setLanorangeMonths(savedScope.selectedMonths);
      setIncludeSeparation(savedScope.includeSeparation);
      setExcludeSeparation(savedScope.excludeSeparation);
      setXiaoxiangAllDates(savedScope.allDates);
      setInvitationAllMonths(savedScope.invitationAllMonths ?? true);
    } else if (taskKind === 'generate') {
      const period = defaultMonthRange();
      setCities([]);
      setStart(period.start);
      setEnd(period.end);
      setSelectedMonths([period.month]);
      setIncludeSeparation(false);
      setExcludeSeparation(true);
      setXiaoxiangAllDates(false);
      setRefreshHistory(false);
    } else {
      const range = defaultMonthRange();
      setCities([]);
      setStart(range.start);
      setEnd(range.end);
      setSelectedMonths([range.month]);
      setLanorangeMonths([range.month]);
      setIncludeSeparation(false);
      setExcludeSeparation(true);
      setXiaoxiangAllDates(false);
    }
    if (!platform) {
      categorySelections.current[previous] = datasets;
      const saved = categorySelections.current[selectionScope] || [];
      setDatasets(saved.filter(moduleDataset));
    }
    if (duplicateApproval) {
      setDuplicateApproval('');
    }
  }

  useEffect(() => {
    if (createAttempt.current) return;
    scopeSelections.current[selectionScope] = {
      cities: [...cities],
      start,
      end,
      selectedMonths: [...selectedMonths],
      includeSeparation,
      excludeSeparation,
      allDates: xiaoxiangAllDates,
      invitationAllMonths,
    };
  }, [selectionScope, cities, start, end, selectedMonths, includeSeparation, excludeSeparation, xiaoxiangAllDates, invitationAllMonths]);
  useEffect(() => {
    const previous = createAttempt.current?.payload;
    if (previous) { setCities(previous.cities); setDatasets(previous.datasets); setStart(previous.start); setEnd(previous.end); setRefreshHistory(!!previous.refresh_history); setWaybillAllCitySend(!!previous.waybill_all_city_send); setXiaoxiangAllDates(!!previous.xiaoxiang_all_dates); setInvitationAllMonths(previous.invitation_all_months !== false); const restoredMonths = Array.isArray(previous.lanorange_months) ? previous.lanorange_months : []; setLanorangeMonths(restoredMonths); if (restoredMonths.length) setSelectedMonths(restoredMonths); setIncludeSeparation(!!previous.include_separation); setExcludeSeparation(previous.exclude_separation??true); }
  }, []);
  const [uncertainRetry, setUncertainRetry] = useState(!!retryAttempt.current);
  const [retryPending, setRetryPending] = useState(false);
  const retryPendingRef = useRef(false);
  const [retryKeys, setRetryKeys] = useState<string[]>([]);
  const [resumingRunId, setResumingRunId] = useState('');
  const resumingRef = useRef(false);
  const [recoveryError, setRecoveryError] = useState<{ runId: string; message: string } | null>(null);
  const [cancelling, setCancelling] = useState(false);
  const [showAllManifestRows, setShowAllManifestRows] = useState(false);
  const [showAllKeyLogs, setShowAllKeyLogs] = useState(false);
  const [downloadingSummaryId, setDownloadingSummaryId] = useState('');
  const downloadingSummaryRef = useRef(false);
  const downloadControllers = useRef(new Set<AbortController>());
  const attemptOpenController = useRef<AbortController | null>(null);
  const [requestError, setRequestError] = useState('');
  const [pollError, setPollError] = useState('');
  const [loadingHistory, setLoadingHistory] = useState(true);
  const refreshRef = useRef<() => Promise<void>>(async () => {});
  const prevRunStatuses = useRef<Map<string, string>>(new Map());
  const platformRef = useRef(platform);
  platformRef.current = platform;
  const optionsLoadedRef = useRef(false);
  const isVisibleRef = useRef(isVisible);
  isVisibleRef.current = isVisible;
  const viewRef = useRef(view);
  viewRef.current = view;
  const [historyMounted, setHistoryMounted] = useState(view === 'history');
  if (view === 'history' && !historyMounted) {
    setHistoryMounted(true);
  }
  const runsFingerprintRef = useRef('');
  const selectedRunFingerprintRef = useRef('');
  const consecutiveRunsPollErrorsRef = useRef(0);

  useEffect(() => () => {
    attemptOpenController.current?.abort();
    for (const controller of downloadControllers.current) controller.abort();
    downloadControllers.current.clear();
  }, [workspaceId]);

  const getJson = useCallback(async (url: string, init: RequestInit = {}) => {
    const requestInit = init.signal
      ? init
      : ({ ...init, signal: AbortSignal.timeout(30000), timeoutMs: 30000 } as RequestInit);
    const response = await apiRef.current(url, requestInit);
    const data = await response.json().catch(() => null);
    if (!response.ok || !data || data.success === false) {
      const rawReason = data?.error ?? data?.detail ?? data?.message;
      const reason =
        typeof rawReason === 'string'
          ? rawReason
          : typeof rawReason?.message === 'string'
            ? rawReason.message
            : typeof data?.message === 'string'
              ? data.message
              : '';
      throw new DownloadRequestError(reason || '下载服务暂不可用，请稍后重试', response.status);
    }
    return data;
  }, []);

  const stationDirectory = useStationDirectory(
    platform === 'xiaoxiang'
      ? 'xiaoxiang'
      : platform === 'lanorange_mdr'
        ? 'lanorange_mdr'
        : 'fengshen',
    apiRef.current,
    platform !== 'payout',
  );

  useEffect(() => {
    const handler = (event: Event) => {
      const detail = (event as CustomEvent)?.detail;
      if (detail && typeof detail === 'object') {
        setPayoutAuthStatuses(detail);
      }
    };
    window.addEventListener('workbench:platform-statuses', handler);
    return () => window.removeEventListener('workbench:platform-statuses', handler);
  }, []);

  const payoutFetchedWorkspaceRef = useRef('');
  useEffect(() => {
    if (platform !== 'payout') return;
    if (payoutFetchedWorkspaceRef.current === workspaceId) return;
    payoutFetchedWorkspaceRef.current = workspaceId;
    let cancelled = false;
    Promise.all(
      (['baize'] as const).map(source =>
        apiRef
          .current(`/api/fengshen-downloads/platform-auth/${source}`, { signal: AbortSignal.timeout(10000) })
          .then(res => (res.ok ? res.json() : null))
          .then(data => (data ? ([source, { ...data, offline: false }] as const) : null))
          .catch(() => null),
      ),
    ).then(entries => {
      if (cancelled) return;
      const updates: Record<string, any> = {};
      for (const entry of entries) {
        if (entry) updates[entry[0]] = entry[1];
      }
      if (Object.keys(updates).length) {
        setPayoutAuthStatuses(prev => ({ ...updates, ...prev }));
      }
    });
    return () => {
      cancelled = true;
    };
  }, [platform, workspaceId]);

  useEffect(() => {
    const controller = new AbortController();
    setOptionsError('');
    if (!optionsLoadedRef.current || optionVersion > 0) {
      setOptionsLoading(true);
    }
    // First paint uses cached options; explicit refresh synchronizes the platform.
    // Options are workspace-wide, so switching platform tabs must NOT trigger a redundant refetch.
    void getJson(`${API_ROOT}/options?${optionVersion ? 'refresh=1' : 'cached=1'}`, { signal: AbortSignal.any([controller.signal, AbortSignal.timeout(20000)]) })
      .then(data => {
        if (controller.signal.aborted) return;
        if (!Array.isArray(data.cities) || !Array.isArray(data.datasets)) throw new Error('下载选项暂不可用，请重试');
        registerGeneratorIds((data.generators || []).map((report: ReportDefinition) => report.id));
        optionsLoadedRef.current = true;
        setOptions(data);
        window.dispatchEvent(new CustomEvent('workbench:city-directory',{detail:data}));
        if (platformRef.current !== 'xiaoxiang') {
          setCities(previous => previous.filter(city => data.cities.some((item: { name: string; disabled?: boolean }) => item.name === city && !item.disabled)));
        }
        setDatasets(previous => previous.filter(dataset => data.datasets.some((item: { id: string }) => item.id === dataset)));
      })
      .catch(error => { if (!controller.signal.aborted) setOptionsError(error instanceof Error ? error.message : '无法加载下载选项'); })
      .finally(() => { if (!controller.signal.aborted) setOptionsLoading(false); });
    return () => controller.abort();
  }, [getJson, workspaceId, optionVersion]);

  const notifyFinishedRuns = (nextRuns: DownloadRun[]) => {
    // 完成通知统一由站内美化卡片承担，这里仅维护状态快照用于去重。
    prevRunStatuses.current = new Map(nextRuns.map(run => [run.id, run.status]));
  };

  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    let busy = false;
    let polling = false;
    let lastHasActive = false;
    const snapshot = async () => {
      if (busy || controller.signal.aborted || document.visibilityState !== 'visible') return;
      busy = true;
      try {
        const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(25000)]);
        const preSelectedId = selectedIdRef.current;
        const wantDetail = isVisibleRef.current && viewRef.current === 'history';
        const runsPromise = getJson(`${API_ROOT}/runs`, { signal });
        const detailPromise =
          wantDetail && preSelectedId
            ? getJson(`${API_ROOT}/runs/${encodeURIComponent(preSelectedId)}`, { signal }).catch(() => null)
            : Promise.resolve(null);
        const [data, prefetchedDetail] = await Promise.all([runsPromise, detailPromise]);
        if (controller.signal.aborted) return;
        consecutiveRunsPollErrorsRef.current = 0;
        const nextRuns: DownloadRun[] = Array.isArray(data.runs) ? data.runs : [];
        lastHasActive = nextRuns.some(run => !TERMINAL_STATUSES.has((run.status || '').toLowerCase()));
        const nextFp = buildTaskListFingerprint(
          nextRuns.map(run => ({
            id: run.id,
            status: run.status,
            phase: run.phase,
            updated_at: run.last_activity_at || run.phase_since || run.created_at,
            error: run.error,
            available_files: run.files?.length ?? 0,
            completed_items: Math.round(Number(run.progress) || 0),
          })),
        );
        if (nextFp !== runsFingerprintRef.current) {
          runsFingerprintRef.current = nextFp;
          setRuns(nextRuns);
          notifyFinishedRuns(nextRuns);
        }
        let id = selectedIdRef.current;
        if ((!id || !nextRuns.some(run => run.id === id)) && nextRuns.length) {
          id = nextRuns[0].id;
          selectedIdRef.current = id;
          setSelectedId(id);
        }
        // Only fetch full run detail when Task Center view is actually visible on screen.
        if (id && isVisibleRef.current && viewRef.current === 'history') {
          const detail =
            prefetchedDetail && preSelectedId === id
              ? prefetchedDetail
              : await getJson(`${API_ROOT}/runs/${encodeURIComponent(id)}`, { signal });
          if (!controller.signal.aborted && selectedIdRef.current === id && detail) {
            const detailRun: DownloadRun | null = detail.run || null;
            const detailFp = detailRun
              ? `${detailRun.id}|${detailRun.status}|${detailRun.phase}|${detailRun.progress}|${detailRun.last_activity_at || detailRun.phase_since || ''}|${detailRun.error || ''}|${detailRun.items?.length || 0}|${detailRun.files?.length || 0}|${detailRun.review_summary?.status || ''}`
              : 'null';
            if (detailFp !== selectedRunFingerprintRef.current) {
              selectedRunFingerprintRef.current = detailFp;
              setSelectedRun(detailRun);
            }
          }
        }
        if (!controller.signal.aborted) setPollError(prev => (prev ? '' : prev));
      } catch (error) {
        if (!controller.signal.aborted) {
          consecutiveRunsPollErrorsRef.current += 1;
          if (consecutiveRunsPollErrorsRef.current >= 2) {
            const rawMsg = error instanceof Error ? error.message : '';
            const errName = (error as { name?: string })?.name || '';
            const friendly =
              errName === 'TimeoutError' ||
              errName === 'AbortError' ||
              /timed out|timeout|aborted|signal is aborted/i.test(rawMsg)
                ? '后台同步繁忙，恢复后自动刷新'
                : /Failed to fetch|NetworkError|Load failed/i.test(rawMsg)
                  ? '后台连接暂时中断，恢复后自动刷新'
                  : rawMsg || '暂时无法更新下载记录';
            setPollError(friendly);
          }
        }
      } finally {
        busy = false;
        if (!controller.signal.aborted) setLoadingHistory(false);
      }
    };
    refreshRef.current = snapshot;
    const tick = async () => {
      if (polling) return;
      polling = true;
      try { await snapshot(); }
      finally {
        polling = false;
        if (!controller.signal.aborted) {
          const delay = computeAdaptivePollDelay({
            hasActiveTasks: lastHasActive,
            isDocumentVisible: document.visibilityState === 'visible',
            isViewActive: isVisibleRef.current && viewRef.current === 'history',
            activeMs: 3500,
            backgroundActiveMs: 8000,
            idleMs: 12000,
            backgroundIdleMs: 20000,
          });
          if (delay !== null) {
            timer = setTimeout(tick, delay);
          }
        }
      }
    };
    const onVisibility = () => {
      clearTimeout(timer);
      if (document.visibilityState === 'visible') void tick();
    };
    void tick();
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      controller.abort();
      clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisibility);
      refreshRef.current = async () => {};
    };
  }, [getJson, workspaceId]);

  useEffect(() => {
    if (isVisible && view === 'history') {
      void refreshRef.current();
    }
  }, [isVisible, view]);

  const datasetLabel = (id: string) => {
    const raw = options?.datasets.find(dataset => dataset.id === id)?.label || DATASET_LABELS[id] || id;
    const cleaned = raw.replaceAll('白泽', '商翼').replaceAll('小象灯塔', '灯塔').replaceAll('小象', '灯塔');
    return getDatasetCardMeta(id, cleaned, globalConfig).title;
  };
  const citySyncedAt = options?.cities_updated_at ? new Date(options.cities_updated_at) : null;
  const citySourceLabel = options?.cities_source === 'fengshen'
    ? `风神同步${citySyncedAt && !Number.isNaN(citySyncedAt.getTime()) ? ` · ${citySyncedAt.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })}` : ''}`
    : '本地配置';
  const activePlatform: DownloadPlatform = platform || 'fengshen';
  const groupedByPlatform = groupDatasetsByPlatform(datasets);
  const activePlatformList = (['fengshen', 'lanorange_mdr', 'payout', 'xiaoxiang'] as const).filter(
    plat => groupedByPlatform[plat].length > 0,
  );
  const activePlatformCount = activePlatformList.length;
  const activeDatasets = platform ? groupedByPlatform[activePlatform] : datasets;
  const dynamicScopeReq = computeDynamicScopeRequirements(activePlatform, activeDatasets);

  const getPlatformScope = (plat: DownloadPlatform) => {
    if (plat === selectionScope) {
      return { cities, start, end, selectedMonths, includeSeparation, excludeSeparation, allDates: xiaoxiangAllDates, invitationAllMonths };
    }
    const saved = scopeSelections.current[plat];
    if (saved) return saved;
    const defRange = defaultMonthRange(plat === 'xiaoxiang');
    return {
      cities: [],
      start: defRange.start,
      end: defRange.end,
      selectedMonths: [defRange.start.slice(0, 7)],
      includeSeparation: false,
      excludeSeparation: true,
      allDates: false,
      invitationAllMonths: true,
    };
  };

  const toggle = (value: string, values: string[], setter: (next: string[]) => void) => setter(values.includes(value) ? values.filter(item => item !== value) : [...values, value]);
  const validDates = DATE_PATTERN.test(start) && DATE_PATTERN.test(end) && start <= end;
  const recentReportMonthCodes = buildRecentMonths(
    resolveYesterdayDate(shanghaiToday()),
    (platform === 'lanorange_mdr' ||
      platform === 'xiaoxiang' ||
      (!platform && activeDatasets.length > 0 && (activeDatasets.every(isMdr) || activeDatasets.every(isXiaoxiang))))
      ? 12
      : 3,
  );
  const rawSelectedDatasets = activeDatasets.filter(id => !isGenerator(id));
  const selectedGeneratorIds = activeDatasets.filter(isGenerator);
  const abnormalRidersOnly =
    activeDatasets.length > 0 &&
    activeDatasets.every(id => id === 'abnormal_riders');
  const hasAbnormalRiders = activeDatasets.includes('abnormal_riders');
  const payoutHasBaize = datasets.includes('baize_employees');
  const payoutBoth = false;
  const baizeOnly: boolean = datasets.length > 0 && datasets.every(isBaize);
  const payoutOnly: boolean = baizeOnly;
  const xiaoxiangOnly: boolean = platform ? platform === 'xiaoxiang' : activeDatasets.length > 0 && activeDatasets.every(isXiaoxiang);
  const archiveOnly: boolean = xiaoxiangOnly && activeDatasets.length > 0 && activeDatasets.every(isRiderArchive);
  const xiaoxiangDated: boolean = xiaoxiangOnly && !archiveOnly;
  const xiaoxiangAllDatesActive = xiaoxiangDated && xiaoxiangAllDates;
  useLayoutEffect(() => {
    if (!xiaoxiangDated && xiaoxiangAllDates) setXiaoxiangAllDates(false);
  }, [xiaoxiangDated, xiaoxiangAllDates]);
  const todayStr = shanghaiToday();
  const yesterday = new Date(todayStr + 'T00:00:00Z'); yesterday.setUTCDate(yesterday.getUTCDate() - 1);
  const dailyDate = yesterday.toISOString().slice(0, 10);
  const waybillOnly =
    activeDatasets.length > 0 &&
    activeDatasets.every(dataset => dataset === 'delivery_waybill');
  const mdrOnly: boolean =
    platform === 'lanorange_mdr' ||
    (!platform && !payoutOnly && !xiaoxiangOnly && !abnormalRidersOnly && activeDatasets.length > 0 && activeDatasets.every(isMdr));
  const mdrNeedsMonths = mdrOnly && rawSelectedDatasets.some(id => id === 'lcmdr_part_price' || id === 'lcmdr_commission_proxy');
  const mdrCommissionOnly = mdrOnly && rawSelectedDatasets.includes('lcmdr_commission_proxy');
  const merchantOnly: boolean =
    rawSelectedDatasets.length > 0 &&
    selectedGeneratorIds.length === 0 &&
    rawSelectedDatasets.every(isMerchant);
  const invitationOrActivityOnly: boolean =
    rawSelectedDatasets.length > 0 &&
    selectedGeneratorIds.length === 0 &&
    rawSelectedDatasets.every(id => id === 'invitation_records' || id === 'offline_referrals' || id === 'rider_activity_detail');
  const invitationAllMonthsActive: boolean = invitationOrActivityOnly && invitationAllMonths;
  const merchantSnapshotOnly: boolean = merchantOnly && !rawSelectedDatasets.includes('attendance_detail') && invitationAllMonths;
  const hasAttendance = activeDatasets.includes('attendance_detail');
  const noCity = payoutOnly || abnormalRidersOnly;
  const noDate = payoutOnly || abnormalRidersOnly;
  const attendanceDateMax = new Date(shanghaiToday() + 'T00:00:00Z'); attendanceDateMax.setUTCDate(attendanceDateMax.getUTCDate() - 1); const attendanceLast = attendanceDateMax.toISOString().slice(0, 10);
  const attendanceDateMin = new Date(shanghaiToday() + 'T00:00:00Z'); attendanceDateMin.setUTCDate(attendanceDateMin.getUTCDate() - 90); const attendanceFirst = attendanceDateMin.toISOString().slice(0, 10);
  const xiaoxiangDateMin = new Date(`${shanghaiToday()}T00:00:00Z`); xiaoxiangDateMin.setUTCDate(xiaoxiangDateMin.getUTCDate() - 365); const xiaoxiangFirst = xiaoxiangDateMin.toISOString().slice(0, 10);
  const maxSelectableDate = hasAttendance
    ? attendanceLast
    : waybillOnly
      ? todayStr
      : dailyDate;
  const priceMonthOptions = recentReportMonthCodes;
  const enabledMonthOptions = priceMonthOptions.filter(month => {
    const monthRange = computeMonthSelectionRange(month, todayStr, { capAtYesterday: !waybillOnly });
    const expectedStart = hasAttendance && monthRange.start < attendanceFirst ? attendanceFirst : monthRange.start;
    const expectedEnd = hasAttendance && monthRange.end > attendanceLast ? attendanceLast : monthRange.end;
    return monthRange.start <= monthRange.end && !(hasAttendance && (monthRange.end < attendanceFirst || monthRange.start > attendanceLast)) && expectedStart <= expectedEnd;
  });
  const activeSelectedMonths = selectedMonths.filter(month => enabledMonthOptions.includes(month)).slice(0, 1);
  const monthRunChunks = !xiaoxiangAllDatesActive && activeSelectedMonths.length > 0
    ? buildMultiMonthRunRanges(activeSelectedMonths, todayStr, {
        capAtYesterday: !waybillOnly,
        minDate: hasAttendance ? attendanceFirst : undefined,
        maxDate: hasAttendance ? attendanceLast : undefined,
        maxDaysPerRun: xiaoxiangDated ? 31 : undefined,
      })
    : [];
  const isPayoutMultiBatchSubmit =
    !createAttempt.current &&
    activePlatformCount === 1 &&
    activePlatformList[0] === 'payout' &&
    payoutBoth;
  const isMultiBatchMonthSubmit =
    !createAttempt.current &&
    !payoutOnly &&
    !archiveOnly &&
    !xiaoxiangAllDatesActive &&
    !abnormalRidersOnly &&
    rawSelectedDatasets.length > 0 &&
    activeSelectedMonths.length > 0 &&
    monthRunChunks.length > 1;
  const xiaoxiangSpanDays = validDates ? Math.round((Date.parse(`${end}T00:00:00Z`) - Date.parse(`${start}T00:00:00Z`)) / 86400000) + 1 : 0;
  const xiaoxiangDateValid = xiaoxiangAllDatesActive
    ? xiaoxiangFirst <= dailyDate
    : activeSelectedMonths.length > 0
      ? monthRunChunks.length > 0 && monthRunChunks.every(chunk => {
          const chunkSpan = computeDateRangeSpanDays(chunk.start, chunk.end) ?? 0;
          return chunk.end <= dailyDate && chunkSpan <= 31;
        })
      : validDates && end <= dailyDate && xiaoxiangSpanDays <= 31;
  const billingPeriodRange=(preset:BillingPeriodPreset)=>{
    const range=xiaoxiangDated
      ? computeLighthousePeriodRange(preset,shanghaiToday())
      : {...computeBillingPeriodRange(preset,shanghaiToday()),blocked:false};
    const nextStart=hasAttendance&&range.start<attendanceFirst?attendanceFirst:range.start;
    const nextEnd=hasAttendance&&range.end>attendanceLast?attendanceLast:range.end;
    return {start:nextStart,end:nextEnd,blocked:range.blocked||nextStart>nextEnd};
  };
  const activeSelectedMonthsKey = activeSelectedMonths.join(',');
  useLayoutEffect(()=>{
    if(!xiaoxiangOnly || xiaoxiangAllDatesActive)return;
    if(activeSelectedMonths.length > 0){
      const chunks = buildMultiMonthRunRanges(activeSelectedMonths, shanghaiToday(), { capAtYesterday: true, maxDaysPerRun: 31 });
      if (chunks.length > 0) {
        const nextStart = chunks[0].start;
        const nextEnd = chunks[chunks.length - 1].end;
        if (start !== nextStart) setStart(nextStart);
        if (end !== nextEnd) setEnd(nextEnd);
      } else {
        const fallback = defaultMonthRange(true);
        const fallbackMonth = fallback.start.slice(0, 7);
        setSelectedMonths([fallbackMonth]);
        setStart(fallback.start);
        setEnd(fallback.end);
      }
      return;
    }
    if(end>dailyDate||start>dailyDate){
      const curMonth = start.slice(0, 7);
      const mRange = computeMonthSelectionRange(curMonth, shanghaiToday(), { capAtYesterday: true });
      if (mRange.start <= mRange.end) {
        setStart(mRange.start);
        setEnd(mRange.end);
      } else {
        const fallback = defaultMonthRange(true);
        setStart(fallback.start);
        setEnd(fallback.end);
      }
    }
  },[xiaoxiangOnly,xiaoxiangAllDatesActive,dailyDate,activeSelectedMonthsKey]);
  useLayoutEffect(() => {
    if (waybillOnly || xiaoxiangOnly || mdrOnly || payoutOnly || archiveOnly || merchantSnapshotOnly || invitationAllMonthsActive || abnormalRidersOnly) return;
    if (end > dailyDate) setEnd(dailyDate);
    if (start > dailyDate) setStart(dailyDate);
  }, [waybillOnly, xiaoxiangOnly, mdrOnly, payoutOnly, archiveOnly, merchantSnapshotOnly, invitationAllMonthsActive, abnormalRidersOnly, dailyDate, start, end]);
  const downloadWorkbenchRef = useRef<HTMLElement | null>(null);
  const merchantDateValid=merchantSnapshotOnly||(hasAttendance?(validDates&&start>=attendanceFirst&&end<=attendanceLast):(validDates&&end<=todayStr));
  const invalidBaizeMix = !platform && datasets.some(isPayoutPlatform) && !datasets.every(isPayoutPlatform);
  const invalidXiaoxiangMix = !platform && datasets.some(isXiaoxiang) && !xiaoxiangOnly;
  const availableMdrProjects = React.useMemo<Array<{ code: string; name: string }>>(() => {
    const raw = (stationDirectory.data?.projects as Array<{ code?: string; name?: string }> | undefined)
      ?? options?.mdr_projects
      ?? [];
    const seen = new Set<string>();
    const list: Array<{ code: string; name: string }> = [];
    for (const item of raw) {
      const name = String(item?.name || '').trim();
      const code = String(item?.code || '').trim();
      if (name && !seen.has(name)) {
        seen.add(name);
        list.push({ code: code || name, name });
      }
    }
    if (list.length === 0) {
      const citySources = (stationDirectory.data?.cities as Array<any> | undefined) ?? options?.mdr_cities ?? [];
      for (const city of citySources) {
        const names: string[] = Array.isArray(city?.project_names) ? city.project_names : [];
        for (const name of names) {
          const clean = String(name || '').trim();
          if (clean && !seen.has(clean)) {
            seen.add(clean);
            list.push({ code: clean, name: clean });
          }
        }
      }
    }
    return list;
  }, [stationDirectory.data?.projects, stationDirectory.data?.cities, options?.mdr_projects, options?.mdr_cities]);

  const availableMdrProjectNamesKey = availableMdrProjects.map(item => item.name).join('\u0001');
  useEffect(() => {
    const allowedNames = availableMdrProjects.map(item => item.name);
    if (allowedNames.length === 0) {
      setMdrSelectedProjects(prev => (prev.length === 0 ? prev : []));
      return;
    }
    const allowedSet = new Set(allowedNames);
    setMdrSelectedProjects(prev => {
      const kept = prev.filter(name => allowedSet.has(name));
      if (kept.length > 0) {
        return kept.length === prev.length ? prev : kept;
      }
      if (allowedSet.has('淘宝闪购')) {
        return ['淘宝闪购'];
      }
      return [allowedNames[0]];
    });
  }, [availableMdrProjectNamesKey]);

  const mdrActiveProjectFilter = React.useMemo(() => {
    if (!(platform === 'lanorange_mdr' || mdrOnly)) return undefined;
    if (mdrSelectedProjects.length === 0) return undefined;
    const codeByName = new Map(availableMdrProjects.map(item => [item.name, item.code]));
    const codes = mdrSelectedProjects
      .map(name => codeByName.get(name))
      .filter((code): code is string => Boolean(code));
    return { codes, names: mdrSelectedProjects };
  }, [platform, mdrOnly, mdrSelectedProjects, availableMdrProjects]);

  const displayedCities = React.useMemo<Array<{ id: string; name: string; disabled?: boolean; note?: string }>>(() => {
    const baseCities = options?.cities ?? [];
    if (platform === 'lanorange_mdr' || mdrOnly) {
      const activeProjectSet = new Set(mdrSelectedProjects);
      const allAuthorizedSelected =
        availableMdrProjects.length > 0 && activeProjectSet.size >= availableMdrProjects.length;
      const matchesProject = (city: any) => {
        if (activeProjectSet.size === 0 || allAuthorizedSelected) return true;
        const pNames: string[] = Array.isArray(city?.project_names) ? city.project_names : [];
        if (pNames.length === 0) return true;
        return pNames.some(name => activeProjectSet.has(name));
      };
      const rawDirCities = stationDirectory.data?.cities ?? [];
      const seenNames = new Set<string>();
      const mdrRealCities: Array<{ id: string; name: string }> = [];
      for (const city of rawDirCities) {
        if (!matchesProject(city)) continue;
        const normalized = String(city?.name || '').trim().replace(/市$/, '');
        const cid = String(city?.id || normalized).trim();
        if (!normalized || !cid || seenNames.has(normalized)) continue;
        seenNames.add(normalized);
        mdrRealCities.push({ id: cid, name: normalized });
      }
      if (mdrRealCities.length > 0) {
        return mdrRealCities;
      }
      const mdrAuthorized = options?.mdr_cities ?? [];
      if (mdrAuthorized.length > 0) {
        return mdrAuthorized
          .filter(matchesProject)
          .map(city => ({
            id: city.id,
            name: city.name.replace(/市$/, ''),
          }));
      }
      return [];
    }
    if (platform !== 'xiaoxiang' && !xiaoxiangOnly) {
      const disabledNames = new Set(baseCities.filter(city => city.disabled).map(city => city.name));
      const dirCities = (stationDirectory.data?.cities ?? [])
        .filter(city => city?.name && !disabledNames.has(String(city.name).trim()))
        .map(city => ({ id: String(city.id || city.name), name: String(city.name).trim() }));
      if (dirCities.length > 0) {
        return dirCities;
      }
      if (options?.cities_source === 'fengshen' && baseCities.length > 0) {
        return baseCities.filter(city => !city.disabled);
      }
      return [];
    }
    const realCities = (stationDirectory.data?.cities ?? [])
      .filter(city => city?.name)
      .map(city => ({ id: city.id || city.name, name: city.name }));
    return sortCitiesWithLanorangeFirst(realCities);
  }, [options?.cities, options?.cities_source, options?.mdr_cities, platform, mdrOnly, xiaoxiangOnly, stationDirectory.data?.cities, mdrSelectedProjects]);
  const selectableCities = displayedCities.filter(city => !city.disabled);
  const selectableCityNames = selectableCities.map(city => city.name).join('\u0001');
  const directorySyncTimeText = React.useMemo(() => {
    if (stationDirectory.data?.status === 'loading' || stationDirectory.data?.status === 'syncing') {
      return '同步中…';
    }
    const rawTs =
      stationDirectory.data?.fetched_at ||
      ((!platform || platform === 'fengshen') && options?.cities_source === 'fengshen' ? options?.cities_updated_at : '');
    if (!rawTs) return '尚未同步';
    const dt = new Date(rawTs);
    if (Number.isNaN(dt.getTime())) return '尚未同步';
    const pad = (n: number) => String(n).padStart(2, '0');
    return `同步于 ${pad(dt.getMonth() + 1)}-${pad(dt.getDate())} ${pad(dt.getHours())}:${pad(dt.getMinutes())}`;
  }, [stationDirectory.data?.status, stationDirectory.data?.fetched_at, platform, options?.cities_source, options?.cities_updated_at]);
  useEffect(() => {
    if (platform === 'lanorange_mdr' || mdrOnly) {
      if (stationDirectory.data?.status !== 'ready' && !options?.mdr_cities?.length) return;
      const known = new Set(selectableCities.map(city => city.name));
      setCities(previous => {
        const kept = previous.filter(name => known.has(name));
        return kept.length === previous.length ? previous : kept;
      });
      return;
    }
    if (stationDirectory.data?.status !== 'ready') return;
    const known = new Set(selectableCities.map(city => city.name));
    setCities(previous => {
      const kept = previous.filter(name => known.has(name));
      return kept.length === previous.length ? previous : kept;
    });
  }, [platform, mdrOnly, options?.mdr_cities?.length, xiaoxiangOnly, stationDirectory.data?.status, selectableCityNames]);
  const invalidMerchantMix=hasAttendance&&!merchantDateValid;

  const fengshenNeedsCities =
    groupedByPlatform.fengshen.length > 0 &&
    !groupedByPlatform.fengshen.every(id => id === 'abnormal_riders' || isBaize(id));
  const fengshenScopeCities = getPlatformScope('fengshen').cities;
  const fengshenMissingCities = fengshenNeedsCities && fengshenScopeCities.length === 0;

  const canSubmit = platform
    ? datasets.length > 0 &&
      !fengshenMissingCities &&
      (activePlatform !== 'lanorange_mdr' || groupedByPlatform.lanorange_mdr.length === 0 || (
        (groupedByPlatform.lanorange_mdr.every(id => id === 'abnormal_riders') || cities.length > 0)
        && (!mdrNeedsMonths || activeSelectedMonths.length > 0 || lanorangeMonths.length > 0)
        && (!mdrCommissionOnly || (activeSelectedMonths.length > 0 ? activeSelectedMonths.length : lanorangeMonths.length) === 1)
      )) &&
      (activePlatform !== 'fengshen' || groupedByPlatform.fengshen.length === 0 || (
        !invalidMerchantMix &&
        (abnormalRidersOnly || invitationAllMonthsActive || (activeSelectedMonths.length > 0 ? monthRunChunks.length > 0 : validDates))
      )) &&
      (activePlatform !== 'xiaoxiang' || groupedByPlatform.xiaoxiang.length === 0 || (
        archiveOnly || xiaoxiangDateValid
      ))
    : datasets.every(moduleDataset) &&
      !invalidBaizeMix &&
        !invalidXiaoxiangMix &&
      !invalidMerchantMix &&
      datasets.length > 0 &&
      (merchantOnly
        ? cities.length > 0 && merchantDateValid
        : archiveOnly || payoutOnly || abnormalRidersOnly ||
          (xiaoxiangDated && xiaoxiangDateValid) ||
          (cities.length > 0 && (invitationAllMonthsActive || (activeSelectedMonths.length > 0 ? monthRunChunks.length > 0 : validDates)))) &&
      (groupedByPlatform.lanorange_mdr.length === 0 || cities.length > 0);

  const monthlyDatasets = rawSelectedDatasets.filter(dataset => MONTHLY_DATASETS.has(dataset));
  const periodDatasets = rawSelectedDatasets.filter(dataset => !isAbnormalRiders(dataset) && !isMdr(dataset) && !MONTHLY_DATASETS.has(dataset) && !SNAPSHOT_DATASETS.has(dataset));
  const followupDatasets = selectedGeneratorIds.filter(id => id !== 'abnormal_riders');
  const monthPreview = monthlyDatasets.length || followupDatasets.length
    ? (activeSelectedMonths.length > 0
        ? activeSelectedMonths.map(m => `${m.slice(0, 4)}年${m.slice(5)}月`)
        : coveredMonths(start, end))
    : [];
  const orderWindowDays = options?.order_window_days || 60;
  const problemWindowDays = options?.problem_window_days || 90;
  const earliestOrderDate = new Date(`${shanghaiToday()}T00:00:00Z`);
  earliestOrderDate.setUTCDate(earliestOrderDate.getUTCDate() - orderWindowDays + 1);
  const earliestOrder = earliestOrderDate.toISOString().slice(0, 10);
  const orderWindowWarning = activeDatasets.some(dataset => ['fraud', 'problem'].includes(dataset)) && (
    activeSelectedMonths.length > 0
      ? monthRunChunks.some(chunk => chunk.start < earliestOrder || chunk.end > dailyDate)
      : (validDates && (start < earliestOrder || end > dailyDate))
  );
  const resolvedLanorangeMonths = (activeSelectedMonths.length > 0
    ? [...activeSelectedMonths]
    : lanorangeMonths.length > 0
      ? [...lanorangeMonths]
      : [start.slice(0, 7)]
  ).filter(m => /^\d{4}-\d{2}$/.test(m)).sort();
  const rawSelection: CreateSelection = {
    task_kind: 'download',
    cities: mdrOnly
      ? cities
      : payoutOnly
        ? ['全部城市']
        : xiaoxiangOnly
          ? (cities.length > 0 ? cities : ['全部城市'])
          : cities,
    datasets: rawSelectedDatasets,
    start: archiveOnly
      ? shanghaiToday()
      : xiaoxiangAllDatesActive
        ? xiaoxiangFirst
        : xiaoxiangDated
          ? (monthRunChunks[0]?.start || start)
          : mdrOnly || payoutOnly || merchantSnapshotOnly || invitationAllMonthsActive
            ? shanghaiToday()
            : (monthRunChunks[0]?.start || start),
    end: archiveOnly
      ? shanghaiToday()
      : xiaoxiangAllDatesActive
        ? dailyDate
        : xiaoxiangDated
          ? (monthRunChunks[monthRunChunks.length - 1]?.end || end)
          : mdrOnly || payoutOnly || merchantSnapshotOnly || invitationAllMonthsActive
            ? shanghaiToday()
            : (monthRunChunks[monthRunChunks.length - 1]?.end || end),
    ...(xiaoxiangAllDatesActive ? { xiaoxiang_all_dates: true } : {}),
    ...(rawSelectedDatasets.some(id => id === 'invitation_records' || id === 'offline_referrals' || id === 'rider_activity_detail') ? { invitation_all_months: invitationAllMonthsActive } : {}),
    ...(refreshHistory && rawSelectedDatasets.some(dataset => ['fraud', 'problem'].includes(dataset)) ? { refresh_history: true } : {}),
    ...(waybillAllCitySend && rawSelectedDatasets.includes('delivery_waybill') ? { waybill_all_city_send: true } : {}),
    ...(mdrNeedsMonths ? { lanorange_months: resolvedLanorangeMonths } : {}),
    ...(mdrOnly && mdrSelectedProjects.length > 0 ? { mdr_projects: mdrSelectedProjects } : {}),
    ...(rawSelectedDatasets.some(isMerchant) ? { merchant_by_city: true } : {}),
    ...(!noCity && !rawSelectedDatasets.every(id => id === 'attendance_detail' || id === 'offline_referrals') && !xiaoxiangOnly ? { exclude_separation: excludeSeparation } : {}),
  };
  const unifiedPayloads = buildUnifiedSubmissionPayloads({
    selectedDatasets: activeDatasets,
    availableGenerators: options?.generators || [],
    rawSelection,
    rawMonthChunks: monthRunChunks,
    isMultiBatchRawMonth: isMultiBatchMonthSubmit,
    cities,
    start,
    end,
    today: shanghaiToday(),
    excludeSeparation,
    followupMode,
    selectedMonths: activeSelectedMonths.length > 0 ? activeSelectedMonths : undefined,
    isGeneratorFn: isGenerator,
  });

  const buildCrossPlatformPayloads = (): CreateSelection[] => {
    const allPayloads: CreateSelection[] = [];
    const today = shanghaiToday();
    for (const plat of ['fengshen', 'lanorange_mdr', 'payout', 'xiaoxiang'] as const) {
      const platDatasets = groupedByPlatform[plat];
      if (!platDatasets.length) continue;
      const pScope = getPlatformScope(plat);

      if (plat === 'lanorange_mdr') {
        const mdrRaw = platDatasets.filter(id => !isGenerator(id));
        const mdrGen = platDatasets.filter(isGenerator);
        if (mdrRaw.length > 0 && cities.length > 0) {
          allPayloads.push({
            task_kind: 'download',
            cities,
            datasets: mdrRaw,
            start: today,
            end: today,
            ...(mdrSelectedProjects.length > 0 ? { mdr_projects: mdrSelectedProjects } : {}),
            ...(mdrRaw.some(id => id === 'lcmdr_part_price' || id === 'lcmdr_commission_proxy')
              ? { lanorange_months: resolvedLanorangeMonths } : {}),
          });
        }
        if (mdrGen.length > 0) {
          const mdrGenPayloads = buildUnifiedSubmissionPayloads({
            selectedDatasets: mdrGen,
            availableGenerators: options?.generators || [],
            rawSelection: { task_kind: 'download', cities: ['全部城市'], datasets: [], start: today, end: today },
            cities: ['全部城市'],
            start: today,
            end: today,
            today,
            excludeSeparation: false,
            isGeneratorFn: isGenerator,
          });
          allPayloads.push(...(mdrGenPayloads as CreateSelection[]));
        }
        continue;
      }

      if (plat === 'payout') {
        for (const datasetId of platDatasets) {
          allPayloads.push({
            task_kind: 'download',
            cities: ['全部城市'],
            datasets: [datasetId],
            start: today,
            end: today,
          });
        }
        continue;
      }

      if (plat === 'xiaoxiang') {
        const xArchiveOnly = platDatasets.every(isRiderArchive);
        const xAllDates = !!pScope.allDates && !xArchiveOnly;
        const xMonths = pScope.selectedMonths.filter(m => priceMonthOptions.includes(m));
        const xChunks = !xArchiveOnly && !xAllDates && xMonths.length > 0
          ? buildMultiMonthRunRanges(xMonths, today, { capAtYesterday: true, maxDaysPerRun: 31 })
          : [];
        const xAllStartDate = new Date(`${today}T00:00:00Z`); xAllStartDate.setUTCDate(xAllStartDate.getUTCDate() - 365);
        const xAllEndDate = new Date(`${today}T00:00:00Z`); xAllEndDate.setUTCDate(xAllEndDate.getUTCDate() - 1);
        const xAllStart = xAllStartDate.toISOString().slice(0, 10);
        const xAllEnd = xAllEndDate.toISOString().slice(0, 10);
        const xRaw: CreateSelection = {
          task_kind: 'download',
          cities: pScope.cities.length > 0 ? pScope.cities : ['全部城市'],
          datasets: platDatasets,
          start: xArchiveOnly ? today : xAllDates ? xAllStart : (xChunks[0]?.start || pScope.start),
          end: xArchiveOnly ? today : xAllDates ? xAllEnd : (xChunks[xChunks.length - 1]?.end || pScope.end),
          ...(xAllDates ? { xiaoxiang_all_dates: true } : {}),
        };
        const xPayloads = buildUnifiedSubmissionPayloads({
          selectedDatasets: platDatasets,
          availableGenerators: options?.generators || [],
          rawSelection: xRaw,
          rawMonthChunks: xChunks,
          isMultiBatchRawMonth: !xArchiveOnly && !xAllDates && xChunks.length > 1,
          cities: xRaw.cities,
          start: xRaw.start,
          end: xRaw.end,
          today,
          excludeSeparation: false,
          selectedMonths: xMonths.length > 0 ? xMonths : undefined,
          isGeneratorFn: isGenerator,
        });
        allPayloads.push(...(xPayloads as CreateSelection[]));
        continue;
      }

      // fengshen (含已迁入的「天津商翼」baize_employees)
      const fBaizeDatasets = platDatasets.filter(isBaize);
      for (const datasetId of fBaizeDatasets) {
        allPayloads.push({
          task_kind: 'download',
          cities: ['全部城市'],
          datasets: [datasetId],
          start: today,
          end: today,
        });
      }
      const fNonBaize = platDatasets.filter(id => !isBaize(id));
      if (!fNonBaize.length) continue;
      const fRawDatasets = fNonBaize.filter(id => !isGenerator(id));
      const fAbnormalOnly = fNonBaize.every(id => id === 'abnormal_riders');
      const fInvitationOrActivityOnly =
        fRawDatasets.length > 0 &&
        fNonBaize.filter(isGenerator).length === 0 &&
        fRawDatasets.every(id => id === 'invitation_records' || id === 'offline_referrals' || id === 'rider_activity_detail');
      const fInvAllMonths = fInvitationOrActivityOnly && (pScope.invitationAllMonths ?? true);
      const fMerchantSnap =
        fRawDatasets.length > 0 &&
        fNonBaize.filter(isGenerator).length === 0 &&
        fRawDatasets.every(isMerchant) &&
        !fRawDatasets.includes('attendance_detail') &&
        fInvAllMonths;
      const fHasAtt = fNonBaize.includes('attendance_detail');
      const fWaybillOnly = fNonBaize.length > 0 && fNonBaize.every(id => id === 'delivery_waybill');
      const fMonths = pScope.selectedMonths.filter(m => priceMonthOptions.includes(m));
      const fChunks = !fAbnormalOnly && !fInvAllMonths && fMonths.length > 0
        ? buildMultiMonthRunRanges(fMonths, today, {
            capAtYesterday: !fWaybillOnly,
            minDate: fHasAtt ? attendanceFirst : undefined,
            maxDate: fHasAtt ? attendanceLast : undefined,
          })
        : [];
      const fRaw: CreateSelection = {
        task_kind: 'download',
        cities: pScope.cities,
        datasets: fRawDatasets,
        start: fMerchantSnap || fInvAllMonths ? today : (fChunks[0]?.start || pScope.start),
        end: fMerchantSnap || fInvAllMonths ? today : (fChunks[fChunks.length - 1]?.end || pScope.end),
        ...(refreshHistory && fRawDatasets.some(d => ['fraud', 'problem'].includes(d)) ? { refresh_history: true } : {}),
        ...(waybillAllCitySend && fRawDatasets.includes('delivery_waybill') ? { waybill_all_city_send: true } : {}),
        ...(fRawDatasets.some(id => id === 'invitation_records' || id === 'offline_referrals' || id === 'rider_activity_detail') ? { invitation_all_months: fInvAllMonths } : {}),
        ...(fRawDatasets.some(isMerchant) ? { merchant_by_city: true } : {}),
        ...(!fAbnormalOnly && !fRawDatasets.every(id => id === 'attendance_detail' || id === 'offline_referrals') ? { exclude_separation: pScope.excludeSeparation } : {}),
      };
      const fPayloads = buildUnifiedSubmissionPayloads({
        selectedDatasets: fNonBaize,
        availableGenerators: options?.generators || [],
        rawSelection: fRaw,
        rawMonthChunks: fChunks,
        isMultiBatchRawMonth: !fAbnormalOnly && fRawDatasets.length > 0 && fChunks.length > 1,
        cities: pScope.cities,
        start: fRaw.start,
        end: fRaw.end,
        today,
        excludeSeparation: pScope.excludeSeparation,
        followupMode,
        selectedMonths: fMonths.length > 0 ? fMonths : undefined,
        isGeneratorFn: isGenerator,
      });
      allPayloads.push(...(fPayloads as CreateSelection[]));
    }
    return allPayloads;
  };

  const crossPlatformPayloads = platform ? buildCrossPlatformPayloads() : unifiedPayloads;
  const isUnifiedMultiBatchSubmit =
    !createAttempt.current &&
    !isPayoutMultiBatchSubmit &&
    crossPlatformPayloads.length > 1;
  const currentSelection: CreateSelection = (crossPlatformPayloads[0] as CreateSelection | undefined) || (unifiedPayloads[0] as CreateSelection | undefined) || rawSelection;
  const currentSelectionKey = selectionKey(currentSelection);
  const matchingRun = (isUnifiedMultiBatchSubmit || isPayoutMultiBatchSubmit || activePlatformCount > 1)
    ? undefined
    : (runs.find(run => !TERMINAL_STATUSES.has(run.status) && selectionKey(run) === currentSelectionKey)
      || (!followupDatasets.length && !datasets.some(isAbnormalRiders) && !merchantOnly ? runs.find(run => selectionKey(run) === currentSelectionKey && !!run.files?.length) : undefined));
  const completedMatch = matchingRun && TERMINAL_STATUSES.has(matchingRun.status) && !!matchingRun.files?.length;
  const formLocked = creating || uncertainCreate;

  const selectRun = (run: DownloadRun) => {
    setView('history');
    selectedIdRef.current = run.id;
    setSelectedId(run.id);
    setSelectedRun(run);
    setRetryKeys([]);
    setRequestError('');
    void refreshRef.current();
  };

  const savePreset = (customName?: string) => {
    const rawName = typeof customName === 'string' ? customName : presetDraft;
    const trimmed = rawName.trim();
    if (!trimmed) return;
    const next = [...presets.filter(preset => preset.name !== trimmed), { name: trimmed, cities: [...cities], datasets: [...datasets] }].slice(-12);
    setPresets(next);
    setPresetDraft('');
    setPresetInputOpen(false);
    try { localStorage.setItem(presetsKey, JSON.stringify(next)); } catch { /* 存储不可用时仅保留在内存 */ }
  };
  const applyPreset = (preset: { name: string; cities: string[]; datasets: string[] }) => {
    categorySelections.current[selectionScope] = datasets;
    if (preset.datasets.some(isGenerator) && platform && platform !== 'fengshen') {
      onSelectPlatform?.('fengshen');
    }
    onTaskKindChange?.('download');
    setCities(preset.cities.filter(city => !options || options.cities.some(item => item.name === city && !item.disabled)));
    setDatasets(preset.datasets.filter(id => !options || options.datasets.some(item => item.id === id)));
    setDuplicateApproval('');
  };
  const removePreset = (name: string) => {
    const next = presets.filter(preset => preset.name !== name);
    setPresets(next);
    try { localStorage.setItem(presetsKey, JSON.stringify(next)); } catch { /* 同上 */ }
  };
  const applyBillingPeriod = (preset: BillingPeriodPreset) => {
    if (formLocked) return;
    const range = billingPeriodRange(preset);
    if (range.blocked) return;
    setXiaoxiangAllDates(false);
    setStart(range.start);
    setEnd(range.end);
    setDuplicateApproval('');
  };
  const toggleXiaoxiangAllDates = (next: boolean) => {
    if (formLocked) return;
    setXiaoxiangAllDates(next);
    if (next) {
      setSelectedMonths([]);
      setStart(xiaoxiangFirst);
      setEnd(dailyDate);
    } else {
      const range = defaultMonthRange(true);
      const month = range.start.slice(0, 7);
      setSelectedMonths([month]);
      setLanorangeMonths([month]);
      setStart(range.start);
      setEnd(range.end);
    }
    setDuplicateApproval('');
    setRequestError('');
  };
  const syncMonthSelection = (nextMonths: string[]) => {
    const valid = nextMonths.filter(m => enabledMonthOptions.includes(m));
    const single = valid.length > 0 ? [valid[0]] : enabledMonthOptions.length > 0 ? [enabledMonthOptions[0]] : [];
    const chunks = buildMultiMonthRunRanges(single, todayStr, {
      capAtYesterday: !waybillOnly,
      minDate: hasAttendance ? attendanceFirst : undefined,
      maxDate: hasAttendance ? attendanceLast : undefined,
      maxDaysPerRun: xiaoxiangDated ? 31 : undefined,
    });
    setXiaoxiangAllDates(false);
    if (invitationOrActivityOnly) setInvitationAllMonths(false);
    setSelectedMonths(single);
    setLanorangeMonths(single);
    if (chunks.length > 0) {
      setStart(chunks[0].start);
      setEnd(chunks[chunks.length - 1].end);
    }
    setDuplicateApproval('');
  };
  const applyMonthSelection = (month: string) => {
    if (formLocked) return;
    if (!enabledMonthOptions.includes(month)) return;
    const nextMonths = selectSingleMonth(month, enabledMonthOptions, activeSelectedMonths);
    if (!nextMonths.length) return;
    syncMonthSelection(nextMonths);
  };

  // 用历史任务的城市/资料/日期预填新建表单
  const prefillFromRun = (run: DownloadRun) => {
    categorySelections.current[selectionScope] = datasets;
    const runMonths = Array.isArray(run.lanorange_months) && run.lanorange_months.length > 0
      ? run.lanorange_months
      : (!run.datasets.every(isAbnormalRiders) && DATE_PATTERN.test(run.start) && DATE_PATTERN.test(run.end)
          ? deriveSelectedMonthsFromRange(run.start, run.end, recentReportMonthCodes)
          : []);
    if (inferTaskKind(run.datasets) === 'generate') {
      const genId = run.datasets.find(isGenerator) || 'payment_binding';
      onSelectReport?.(genId);
      onTaskKindChange?.('generate');
    } else {
      onTaskKindChange?.('download');
      setDatasets(run.datasets.filter(id => !isGenerator(id) && (!options || options.datasets.some(item => item.id === id))));
    }
    setCities(run.cities.filter(city => city !== '全部城市' && (!options || options.cities.some(item => item.name === city && !item.disabled))));
    if (!run.datasets.every(isAbnormalRiders) && DATE_PATTERN.test(run.start) && DATE_PATTERN.test(run.end)) { setStart(run.start); setEnd(run.end); }
    setRefreshHistory(false);
    setWaybillAllCitySend(run.waybill_all_city_send === true);
    setLanorangeMonths(Array.isArray(run.lanorange_months) ? run.lanorange_months : []);
    setXiaoxiangAllDates(run.xiaoxiang_all_dates === true);
    setInvitationAllMonths(run.invitation_all_months !== false);
    setSelectedMonths(run.xiaoxiang_all_dates === true ? [] : runMonths);
    setIncludeSeparation(false);
    setExcludeSeparation(run.exclude_separation??true);
    setDuplicateApproval('');
    setRequestError('');
    setView('create');
  };

  const resetDownloadSelectionAfterSubmit = () => {
    const range = defaultMonthRange();
    setDatasets([]);
    setCities([]);
    setStart(range.start);
    setEnd(range.end);
    setSelectedMonths([range.month]);
    setLanorangeMonths([range.month]);
    setWaybillAllCitySend(false);
    setXiaoxiangAllDates(false);
    setInvitationAllMonths(true);
    setIncludeSeparation(false);
    setExcludeSeparation(true);
    setRefreshHistory(false);
    setDuplicateApproval('');
    categorySelections.current[selectionScope] = [];
    delete scopeSelections.current[selectionScope];
  };

  const startDownload = async (confirmedKey?: string) => {
    if (creatingRef.current || !options || (!createAttempt.current && !canSubmit)) return;
    if (!createAttempt.current && matchingRun && !TERMINAL_STATUSES.has(matchingRun.status)) { selectRun(matchingRun); return; }
    if (!createAttempt.current && completedMatch && duplicateApproval !== currentSelectionKey) { selectRun(matchingRun!); return; }

    if (isPayoutMultiBatchSubmit) {
      creatingRef.current = true;
      setCreating(true);
      setRequestError('');
      try {
        const today = shanghaiToday();
        const createdRuns: DownloadRun[] = [];
        for (const datasetId of datasets.filter(isPayoutPlatform)) {
          const singlePayload: CreateSelection = {
            task_kind: 'download',
            cities: ['全部城市'],
            datasets: [datasetId],
            start: today,
            end: today,
          };
          const data = await getJson(`${API_ROOT}/runs`, {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ ...singlePayload, request_id: newRequestId() }),
          });
          if (!data.run?.id) throw new Error('部分发薪平台未取得下载任务，请刷新记录确认');
          createdRuns.push(data.run);
        }
        const lastRun = createdRuns[createdRuns.length - 1];
        setDuplicateApproval('');
        setRuns(previous => [...createdRuns.slice().reverse(), ...previous.filter(item => !createdRuns.some(c => c.id === item.id))]);
        selectedIdRef.current = lastRun.id;
        setSelectedId(lastRun.id);
        setSelectedRun(lastRun);
        const taskName = `${createdRuns.flatMap(r => r.datasets).map(datasetLabel).join('、')}（共 ${createdRuns.length} 批）`;
        setSubmittedTaskInfo({ id: lastRun.id, name: taskName });
        notifyTaskCreated(lastRun.id, taskName, createdRuns);
        resetDownloadSelectionAfterSubmit();
        void refreshRef.current();
      } catch (error) {
        setRequestError(error instanceof Error ? error.message : '部分发薪平台提交失败，请刷新记录查看后再重试');
      } finally {
        creatingRef.current = false;
        setCreating(false);
      }
      return;
    }

    if (isUnifiedMultiBatchSubmit) {
      creatingRef.current = true;
      setCreating(true);
      setRequestError('');
      try {
        const createdRuns: DownloadRun[] = [];
        for (const payload of crossPlatformPayloads) {
          const data = await getJson(`${API_ROOT}/runs`, {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ ...payload, request_id: newRequestId() }),
          });
          if (!data.run?.id) throw new Error('部分任务未取得执行回执，请刷新记录确认');
          createdRuns.push(data.run);
        }
        const lastRun = createdRuns[createdRuns.length - 1];
        setDuplicateApproval('');
        setRuns(previous => [...createdRuns.slice().reverse(), ...previous.filter(item => !createdRuns.some(c => c.id === item.id))]);
        selectedIdRef.current = lastRun.id;
        setSelectedId(lastRun.id);
        setSelectedRun(lastRun);
        const taskName = `${[...new Set(createdRuns.flatMap(r => r.datasets))].map(datasetLabel).join('、')}（共 ${createdRuns.length} 批）`;
        setSubmittedTaskInfo({ id: lastRun.id, name: taskName });
        notifyTaskCreated(lastRun.id, taskName, createdRuns);
        resetDownloadSelectionAfterSubmit();
        void refreshRef.current();
      } catch (error) {
        setRequestError(error instanceof Error ? error.message : '部分任务提交失败，请刷新记录查看后再重试');
      } finally {
        creatingRef.current = false;
        setCreating(false);
      }
      return;
    }

    createAttempt.current = retainAttempt(createAttempt.current, currentSelection);
    storeAttempt(createStorageKey, createAttempt.current);
    creatingRef.current = true;
    setCreating(true);
    setRequestError('');
    try {
      const data = await getJson(`${API_ROOT}/runs`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...createAttempt.current.payload, request_id: createAttempt.current.request_id }),
      });
      if (!data.run?.id) throw new Error('未取得下载任务，请刷新记录确认后再试');
      const run: DownloadRun = data.run;
      createAttempt.current = null; storeAttempt(createStorageKey, null); setUncertainCreate(false); setDuplicateApproval('');
      setRuns(previous => [run, ...previous.filter(item => item.id !== run.id)]);
      selectedIdRef.current = run.id;
      setSelectedId(run.id);
      setSelectedRun(run);
      const taskName = run.datasets.map(datasetLabel).join('、');
      setSubmittedTaskInfo({ id: run.id, name: taskName });
      notifyTaskCreated(run.id, taskName, [run]);
      resetDownloadSelectionAfterSubmit();
      void refreshRef.current();
    } catch (error) {
      const preflightCancelled = isAuthPreflightCancelledError(error);
      const rejected = preflightCancelled || (error instanceof DownloadRequestError && [400, 401, 403, 404, 409, 415, 422].includes(error.status));
      if (rejected) { createAttempt.current = null; storeAttempt(createStorageKey, null); }
      setUncertainCreate(!rejected);
      setRequestError(preflightCancelled ? '' : rejected ? error.message : '下载请求结果尚未确认。请使用“重新确认原请求”，系统会沿用同一请求编号，不会盲目新建任务。');
    } finally {
      creatingRef.current = false;
      setCreating(false);
    }
  };

  const reportActiveMonths = selectedMonths.filter(month => recentReportMonthCodes.includes(month));
  const reportPayloads = activeReport
    ? buildGenerateBatchPayloads(
        [activeReport],
        cities,
        start,
        end,
        shanghaiToday(),
        {
          excludeSeparation,
          followupMode: activeReport.id === 'abnormal_followup' ? followupMode : undefined,
          refreshHistory: activeReport.id === 'problem' ? refreshHistory : undefined,
          selectedMonths:
            activeReport.scope === 'city_month' && reportActiveMonths.length > 0
              ? reportActiveMonths
              : undefined,
        },
      )
    : [];
  const reportRangeWithinWindow =
    activeReport?.scope !== 'city_range' ||
    activeReport.id !== 'problem' ||
    isWithinOrderWindow(start, end, shanghaiToday(), problemWindowDays);
  const reportCanSubmit = Boolean(
    activeReport &&
    (activeReport.scope === 'all' ||
      (cities.length > 0 && reportPayloads.length > 0 && validDates && reportRangeWithinWindow)),
  );
  const singleReportSelection = reportPayloads.length === 1 ? (reportPayloads[0] as CreateSelection) : undefined;
  const singleReportKey = singleReportSelection ? selectionKey(singleReportSelection) : '';
  const reportMatchingRun = singleReportSelection
    ? runs.find(run => !TERMINAL_STATUSES.has(run.status) && selectionKey(run) === singleReportKey)
      || runs.find(run => selectionKey(run) === singleReportKey && !!run.files?.length)
    : undefined;
  const reportCompletedMatch = Boolean(
    reportMatchingRun && TERMINAL_STATUSES.has(reportMatchingRun.status) && reportMatchingRun.files?.length,
  );

  const startReportGeneration = async () => {
    if (creatingRef.current || !options || !activeReport || (!createAttempt.current && !reportCanSubmit)) return;
    if (!createAttempt.current && reportMatchingRun && !TERMINAL_STATUSES.has(reportMatchingRun.status)) {
      selectRun(reportMatchingRun);
      return;
    }
    if (!createAttempt.current && reportCompletedMatch && duplicateApproval !== singleReportKey) {
      selectRun(reportMatchingRun!);
      return;
    }

    if (!createAttempt.current && reportPayloads.length > 1) {
      creatingRef.current = true;
      setCreating(true);
      setRequestError('');
      try {
        const createdRuns: DownloadRun[] = [];
        for (const payload of reportPayloads) {
          const data = await getJson(`${API_ROOT}/runs`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ ...payload, request_id: newRequestId() }),
          });
          if (!data.run?.id) throw new Error('部分报表任务未取得执行回执，请刷新记录确认');
          createdRuns.push(data.run);
        }
        const lastRun = createdRuns[createdRuns.length - 1];
        setDuplicateApproval('');
        setRuns(previous => [...createdRuns.slice().reverse(), ...previous.filter(item => !createdRuns.some(c => c.id === item.id))]);
        const taskName = `${activeReport.label}（共 ${createdRuns.length} 批）`;
        selectedIdRef.current = lastRun.id;
        setSelectedId(lastRun.id);
        setSelectedRun(lastRun);
        setSubmittedTaskInfo({ id: lastRun.id, name: taskName });
        notifyTaskCreated(lastRun.id, taskName, createdRuns);
        void refreshRef.current();
      } catch (error) {
        setRequestError(error instanceof Error ? error.message : '业务报表提交失败，请刷新记录查看后再重试');
      } finally {
        creatingRef.current = false;
        setCreating(false);
      }
      return;
    }

    if (!singleReportSelection && !createAttempt.current) return;
    createAttempt.current = retainAttempt(createAttempt.current, singleReportSelection!);
    storeAttempt(createStorageKey, createAttempt.current);
    creatingRef.current = true;
    setCreating(true);
    setRequestError('');
    try {
      const data = await getJson(`${API_ROOT}/runs`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...createAttempt.current.payload, request_id: createAttempt.current.request_id }),
      });
      if (!data.run?.id) throw new Error('未取得报表任务，请刷新记录确认后再试');
      const run: DownloadRun = data.run;
      createAttempt.current = null;
      storeAttempt(createStorageKey, null);
      setUncertainCreate(false);
      setDuplicateApproval('');
      setRuns(previous => [run, ...previous.filter(item => item.id !== run.id)]);
      selectedIdRef.current = run.id;
      setSelectedId(run.id);
      setSelectedRun(run);
      setSubmittedTaskInfo({ id: run.id, name: activeReport.label });
      notifyTaskCreated(run.id, activeReport.label, [run]);
      void refreshRef.current();
    } catch (error) {
      const preflightCancelled = isAuthPreflightCancelledError(error);
      const rejected = preflightCancelled || (error instanceof DownloadRequestError && [400, 401, 403, 404, 409, 415, 422].includes(error.status));
      if (rejected) {
        createAttempt.current = null;
        storeAttempt(createStorageKey, null);
      }
      setUncertainCreate(!rejected);
      setRequestError(preflightCancelled ? '' : rejected ? error.message : '报表请求结果尚未确认。请点击“确认原请求”，系统会沿用同一请求编号，不会盲目新建任务。');
    } finally {
      creatingRef.current = false;
      setCreating(false);
    }
  };

  const retrySelected = async (only?: ItemSelection | ItemSelection[]) => {
    if (retryPendingRef.current || (!retryAttempt.current && !selectedRun)) return;
    const isOnlyArray = Array.isArray(only);
    const selected = selectedRun?.items?.filter(item => {
      if (isOnlyArray) {
        return only.some(target => itemKey(target) === itemKey(item)) && recoverable(item);
      }
      return (only ? itemKey(only) === itemKey(item) : retryKeys.includes(itemKey(item))) && recoverable(item);
    }) || [];
    if (!retryAttempt.current && !selected.length) return;
    if (!retryAttempt.current) retryAttempt.current = retainAttempt(null, { runId: selectedRun!.id, items: selected.map(({ city, dataset, start, end }) => ({ city, dataset, start, end })) });
    storeAttempt(retryStorageKey, retryAttempt.current);
    retryPendingRef.current = true; setRetryPending(true); setRequestError('');
    try {
      const attempt = retryAttempt.current;
      const data = await getJson(`${API_ROOT}/runs/${encodeURIComponent(attempt.payload.runId)}/retry`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ items: attempt.payload.items, request_id: attempt.request_id }),
      });
      if (!data.run?.id) throw new Error('未取得分项处理任务');
      retryAttempt.current = null; storeAttempt(retryStorageKey, null); setUncertainRetry(false); setRetryKeys([]);
      setRuns(previous => [data.run, ...previous.filter(run => run.id !== data.run.id)]);
      selectRun(data.run);
    } catch (error) {
      const preflightCancelled = isAuthPreflightCancelledError(error);
      const rejected = preflightCancelled || (error instanceof DownloadRequestError && [400, 401, 403, 404, 409, 415, 422].includes(error.status));
      if (rejected) { retryAttempt.current = null; storeAttempt(retryStorageKey, null); }
      setUncertainRetry(!rejected);
      setRequestError(preflightCancelled ? '' : rejected ? error.message : '分项操作结果尚未确认，请重新确认原分项请求；不会更换请求编号或重新发起不明导出。');
    } finally { retryPendingRef.current = false; setRetryPending(false); }
  };

  const cancelDownload = async () => {
    if (!selectedRun || cancelling) return;
    const id = selectedRun.id;
    setCancelling(true);
    setRequestError('');
    try {
      const data = await getJson(`${API_ROOT}/runs/${encodeURIComponent(id)}/cancel`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}',
      });
      if (selectedIdRef.current === id && data.run) setSelectedRun(data.run);
      void refreshRef.current();
    } catch (error) {
      setRequestError(error instanceof Error ? error.message : '无法停止任务');
    } finally { setCancelling(false); }
  };

  const resumeDetail = async () => {
    if (resumingRef.current || !canRecoverDetail(selectedRun)) return;
    const id = selectedRun!.id;
    resumingRef.current = true;
    setResumingRunId(id);
    setRecoveryError(null);
    try {
      const data = await getJson(`${API_ROOT}/runs/${encodeURIComponent(id)}/resume-detail`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}',
      });
      if (!data.run?.id || data.run.id === id) throw new Error('恢复任务状态尚未确认，请刷新下载记录查看，不要重新发起导出');
      const run: DownloadRun = { ...data.run, recovery_of: data.run.recovery_of || id };
      setRuns(previous => [run, ...previous.filter(item => item.id !== run.id)]);
      selectedIdRef.current = run.id;
      setSelectedId(run.id);
      setSelectedRun(run);
      setView('history');
      void refreshRef.current();
    } catch (error) {
      const uncertain = error instanceof Error && ['TimeoutError', 'AbortError', 'TypeError'].includes(error.name);
      setRecoveryError({
        runId: id,
        message: uncertain ? '恢复请求结果尚未确认，请刷新下载记录查看，不要重新发起导出'
          : error instanceof Error ? error.message : '恢复未能启动，请查看下载记录，不要重新发起导出',
      });
    } finally {
      resumingRef.current = false;
      setResumingRunId('');
    }
  };

  const downloadSummary = async () => {
    if (!selectedRun || downloadingSummaryRef.current || !TERMINAL_STATUSES.has(selectedRun.status.toLowerCase())) return;
    const run = selectedRun;
    const controller = new AbortController();
    downloadControllers.current.add(controller);
    downloadingSummaryRef.current = true;
    setDownloadingSummaryId(run.id);
    setRequestError('');
    try {
      const response = await apiRef.current(`${API_ROOT}/runs/${encodeURIComponent(run.id)}/summary`, { signal: AbortSignal.any([controller.signal, AbortSignal.timeout(30000)]) });
      if (!response.ok) {
        const data = await response.json().catch(() => null);
        throw new Error(typeof data?.detail === 'string' ? data.detail : typeof data?.error === 'string' ? data.error : '下载说明暂不可用，请稍后重试');
      }
      const code = run.archive_code || run.id.slice(0, 6).toUpperCase();
      const blob = await readDownloadResponse(response, `下载说明_${code}.txt`);
      if (!controller.signal.aborted) saveBlobToDevice(blob, `下载说明_${code}.txt`);
    } catch (error) {
      if (!controller.signal.aborted) setRequestError(error instanceof Error ? error.message : '下载说明保存失败，请重试');
    } finally {
      downloadControllers.current.delete(controller);
      downloadingSummaryRef.current = false;
      setDownloadingSummaryId('');
    }
  };

  const [rawBusy, setRawBusy] = useState(false);
  const rawBusyRef = useRef(false);
  const downloadRawBundle = async () => {
    if (!selectedRun || rawBusyRef.current) return;
    rawBusyRef.current = true; setRawBusy(true);
    setRequestError('');
    try {
      const response = await apiRef.current(`${API_ROOT}/runs/${selectedRun.id}/raw-bundle`, { signal: AbortSignal.timeout(120000) });
      if (!response.ok) { const data = await response.json().catch(() => ({})); throw new Error(data.detail || '原始资料领取失败'); }
      saveDownloadBlob(await readDownloadResponse(response, `原始资料_${selectedRun.id.slice(0, 8)}.zip`), `原始资料_${selectedRun.id.slice(0, 8)}.zip`);
    } catch (error) { setRequestError(downloadErrorMessage(error)); }
    finally { rawBusyRef.current = false; setRawBusy(false); }
  };

  const [fileBusy, setFileBusy] = useState('');
  const [rawSources, setRawSources] = useState<Array<{ id: string; label: string; name: string; bytes: number; elapsed_seconds?: number | null; status: string }>>([]);
  const fileBusyRef = useRef(false);
  const rawSourcesBucket = !selectedRun?.status
    ? 'none'
    : selectedRun.status.toLowerCase() === 'queued'
      ? 'queued'
      : TERMINAL_STATUSES.has(selectedRun.status.toLowerCase())
        ? 'terminal'
        : 'active';
  useEffect(() => {
    const runId = selectedRun?.id;
    if (!runId || !isVisible || view !== 'history' || rawSourcesBucket === 'queued') {
      if (!runId || rawSourcesBucket === 'queued') setRawSources([]);
      return;
    }
    let cancelled = false;
    void (async () => {
      try {
        const resp = await apiRef.current(`${API_ROOT}/runs/${encodeURIComponent(runId)}/raw-sources`, {
          cache: 'no-store',
        });
        if (!resp.ok || cancelled) return;
        const data = await resp.json();
        if (!cancelled && Array.isArray(data?.sources)) {
          setRawSources(data.sources);
        }
      } catch {
        if (!cancelled) setRawSources([]);
      }
    })();
    return () => { cancelled = true; };
  }, [selectedRun?.id, rawSourcesBucket, isVisible, view]);
  const downloadFile = async (id: string, name: string) => {
    if (!selectedRun || fileBusyRef.current) return;
    fileBusyRef.current = true; setFileBusy(id); setRequestError('');
    try { await downloadOutput(`${API_ROOT}/runs/${selectedRun.id}/files/${id}`, workspaceId, name, apiRef.current); }
    catch (error) { setRequestError(error instanceof Error ? error.message : '文件领取失败，请重试'); }
    finally { fileBusyRef.current = false; setFileBusy(''); }
  };
  const downloadRawSource = async (sourceId: string, name: string) => {
    if (!selectedRun || fileBusyRef.current) return;
    fileBusyRef.current = true; setFileBusy(`raw:${sourceId}`); setRequestError('');
    try { await downloadOutput(`${API_ROOT}/runs/${selectedRun.id}/raw-sources/${encodeURIComponent(sourceId)}`, workspaceId, name, apiRef.current); }
    catch (error) { setRequestError(error instanceof Error ? error.message : '原始资料下载失败，请重试'); }
    finally { fileBusyRef.current = false; setFileBusy(''); }
  };
  const formatManifestBytes = (bytes?: number) => {
    if (!bytes || !Number.isFinite(bytes) || bytes <= 0) return '';
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  };
  const panel = 'rounded-xl border border-[var(--wbx-border)] bg-[var(--wbx-surface)]';
  const smallButton = 'inline-flex items-center justify-center gap-1.5 rounded-lg border border-[var(--wbx-border-strong)] bg-[var(--wbx-surface)] px-3 py-2 text-xs text-[var(--wbx-text-secondary)] hover:bg-[var(--wbx-surface-hover)] disabled:opacity-40 disabled:cursor-not-allowed';
  const activeRun = selectedRun && !TERMINAL_STATUSES.has(selectedRun.status.toLowerCase());
  const waitingLogin = selectedRun && (selectedRun.phase === 'waiting_login' || ['waiting_login', 'waiting_for_login', 'login_required', 'waiting_auth'].includes(selectedRun.status.toLowerCase()));
  const selectedRecoverable = selectedRun?.items?.filter(recoverable) || [];
  const effectiveChunkCount = isMultiBatchMonthSubmit ? monthRunChunks.length : 1;
  const subitemCount = merchantOnly
    ? cities.length * datasets.length
    : payoutBoth
      ? 2
      : baizeOnly
        ? 1
        : xiaoxiangOnly
          ? datasets.length * effectiveChunkCount
          : mdrOnly
            ? datasets.filter(isMdr).length * Math.max(1, cities.length)
            : abnormalRidersOnly
              ? 1
              : cities.length * (
                  periodDatasets.length * effectiveChunkCount +
                  followupDatasets.length * Math.max(1, monthPreview.length) +
                  rawSelectedDatasets.filter(value => SNAPSHOT_DATASETS.has(value)).length +
                  monthlyDatasets.length * Math.max(1, monthPreview.length)
                ) +
                (hasAbnormalRiders ? 1 : 0);
  const effectiveRailPlatform =
    platform && activeDatasets.length === 0 && activePlatformCount === 1 && activePlatformList[0]
      ? activePlatformList[0]
      : platform;
  const railPayoutOnly = baizeOnly;
  const railXiaoxiangOnly =
    effectiveRailPlatform
      ? effectiveRailPlatform === 'xiaoxiang'
      : datasets.length > 0 && datasets.every(isXiaoxiang);
  const railArchiveOnly =
    railXiaoxiangOnly && datasets.length > 0 && datasets.every(isRiderArchive);
  const railXiaoxiangDated = railXiaoxiangOnly && !railArchiveOnly;
  const railMdrOnly =
    effectiveRailPlatform === 'lanorange_mdr' ||
    (!effectiveRailPlatform && !railPayoutOnly && !railXiaoxiangOnly && !abnormalRidersOnly && datasets.length > 0 && datasets.every(isMdr));
  const railNoCity = railPayoutOnly || abnormalRidersOnly;
  const railNoDate = railPayoutOnly || abnormalRidersOnly;

  const submitReady = !!uncertainCreate || canSubmit;
  const railSummary = buildExecutionRailSummary({
    datasetsCount: datasets.length,
    cities: railPayoutOnly || abnormalRidersOnly ? [] : cities,
    start,
    end,
    selectedMonths: activeSelectedMonths,
    noCity: railNoCity,
    noDate: railNoDate,
    archiveOnly: railArchiveOnly,
    xiaoxiangDated: railXiaoxiangDated,
    xiaoxiangOnly: railXiaoxiangOnly,
    blueOnly: railMdrOnly,
    baizeOnly,
    payoutOnly: railPayoutOnly,
    payoutBoth,
    abnormalRidersOnly,
    generatedCount: datasets.filter(isGenerator).length,
    rawCount: datasets.filter(id => !isGenerator(id)).length,
    merchantOnly,
    merchantSnapshotOnly,
    invitationAllMonthsActive,
    merchantDateValid,
    validDates,
    includeSeparation,
    excludeSeparation,
    subitemCount,
    submitReady,
  });

  /**
   * 预计任务量展示文案（US-1.2）：跨平台提交以批数计；其余走 `railSummary` 派生值；
   * 无有效选择时显示「—」（不显示 0）。
   */
  const estimateText = (() => {
    if (activePlatformCount > 1 && crossPlatformPayloads.length > 0) return `${crossPlatformPayloads.length} 批`;
    if (!railSummary.estimateValue) return '—';
    return `${railSummary.estimateValue} ${railSummary.estimateUnit}`.trim();
  })();

  /** 引导到 02 作用范围与账期 城市区（跨平台时先切回风神平台再定位）。 */
  const goToCitiesStep = () => {
    if (platform && platform !== 'fengshen' && platform !== 'lanorange_mdr') {
      onSelectPlatform?.('fengshen');
      setTimeout(() => scrollToStep('cities'), 80);
      return;
    }
    scrollToStep('cities');
  };

  /**
   * 右栏缺项提示（架构 §4.3 改造点 10）：四个分支合并为**单一** `wbx-hint` 渲染，
   * 文案/样式只此一套，`run` 存在时整行可点击定位。
   */
  const railHint: {text: string; tone: 'guide' | 'warn'; title?: string; run?: () => void} | null = (() => {
    if (!canSubmit && !uncertainCreate && !creating && !platform && groupedByPlatform.lanorange_mdr.length > 0 && cities.length === 0) {
      return {
        text: '请为蓝橙资料选择至少 1 个城市',
        tone: 'guide',
        title: '点击定位至城市选择',
        run: goToCitiesStep,
      };
    }
    if (!canSubmit && !uncertainCreate && !creating && mdrOnly && cities.length === 0) {
      return {
        text: '请为蓝橙资料选择至少 1 个城市',
        tone: 'guide',
        title: '点击定位至城市选择',
        run: goToCitiesStep,
      };
    }
    if (!canSubmit && !uncertainCreate && !creating && mdrCommissionOnly && resolvedLanorangeMonths.length > 1) {
      return {
        text: '佣金代领一次只能导出一个月份，请只勾选 1 个月',
        tone: 'warn',
        title: '点击定位至月份选择',
        run: () => scrollToStep('period'),
      };
    }
    if (!submitReady && datasets.length === 0) {
      return {
        text: '请先在左侧勾选至少 1 项待采集资料',
        tone: 'guide',
        title: '点击定位至「01 选择资料」',
        run: () => scrollToStep('datasets'),
      };
    }
    if (!canSubmit && !uncertainCreate && !creating && fengshenMissingCities) {
      return {
        text: '请为风神数据选择至少 1 个城市 · 定位',
        tone: 'guide',
        title: '点击定位至风神数据「02 作用范围与账期」城市选择',
        run: goToCitiesStep,
      };
    }
    if (!submitReady && railSummary.blockerHint) {
      const needsPeriod = !validDates;
      return {
        text: railSummary.blockerHint,
        tone: 'guide',
        title: needsPeriod ? '点击定位至「02 作用范围与账期」账期配置' : '点击定位至「02 作用范围与账期」城市选择',
        run: needsPeriod ? () => scrollToStep('period') : goToCitiesStep,
      };
    }
    return null;
  })();

  const progress = Math.max(0, Math.min(100, Number(selectedRun?.progress) || 0));
  const summaryDetail = selectedRun?.summary_progress;
  const summarizing = selectedRun?.phase === 'summarizing';
  const runStatusLabel = summarizing ? '汇总合并中' : selectedRun ? statusInfo(selectedRun.status).label : '';
  const summaryMonth = summaryDetail?.month ? `${Number(summaryDetail.month.slice(5))}月` : '';
  const summaryHint = !summarizing ? '' : summaryDetail?.stage === 'failed'
    ? '汇总合并未完成，城市文件已保留，请查看错误提示。'
    : `资料项已结束，正在生成多城市汇总${summaryMonth ? `（${summaryMonth}）` : ''}${summaryDetail?.total ? `：${summaryDetail.current || 0}/${summaryDetail.total} 个城市` : ''}${summaryDetail?.city ? ` · 正在合并 ${summaryDetail.city}` : ''}。`;
  const summary = selectedRun?.summary && typeof selectedRun.summary === 'object' ? selectedRun.summary : null;

  const runningCount = runs.filter(run => !TERMINAL_STATUSES.has(run.status.toLowerCase())).length;
  useEffect(() => { onActiveCountChange?.(runningCount); }, [runningCount, onActiveCountChange]);
  const failedItems = selectedRun?.items?.filter(item => ['error', 'failed', 'interrupted'].includes(item.status)) || [];
  const choiceStyle = (selected: boolean) => `flex min-w-0 cursor-pointer items-center gap-2.5 rounded-lg border px-3.5 py-2.5 text-sm transition-all select-none ${selected ? 'border-[var(--wbx-primary)] bg-[var(--wbx-primary-soft)] text-[var(--wbx-primary)] font-medium shadow-2xs' : 'border-[var(--wbx-border)] bg-[var(--wbx-surface)] text-[var(--wbx-text-secondary)] hover:border-[var(--wbx-border-strong)] hover:bg-[var(--wbx-surface-hover)]'}`;
  const primaryButton = 'wb-primary';
  const fieldStyle = 'min-w-0 w-full rounded-lg border border-[var(--wbx-border-strong)] bg-[var(--wbx-surface)] px-3 py-2 text-sm text-[var(--wbx-text)] focus:border-[var(--wbx-primary)] focus:outline-none [color-scheme:light]';

  return (
    <div className="relative z-10 mx-auto flex w-full max-w-full min-w-0 flex-col gap-4 pb-5 text-[var(--wbx-text)]">
      {!embedded && <header className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="flex items-center gap-2.5 text-xl font-semibold"><CloudDownload size={23} className="text-[var(--wbx-primary)]" />下载中心</h1>
          <p className="mt-1.5 text-sm text-[var(--wbx-text-muted)]">新建下载、跟踪进度、浏览产出文件；风神资料按城市与日期，新蓝橙按授权城市导出。</p>
        </div>
      </header>}

      {!hideNavigation && <nav aria-label="下载中心导航" className="flex gap-1 border-b border-[var(--wbx-border)]">
        {([['create', '新建下载'], ['history', '下载记录']] as const).map(([key, title]) => <button key={key} type="button" aria-pressed={view === key} onClick={() => setView(key)} className={`border-b-2 px-4 pb-3 pt-2 text-sm font-medium ${view === key ? 'border-[var(--wbx-primary)] text-[var(--wbx-primary)]' : 'border-transparent text-[var(--wbx-text-muted)] hover:text-[var(--wbx-text)]'}`}>
          {title}{key === 'history' && runningCount > 0 && <span className="ml-2 rounded-full bg-[var(--wbx-primary-soft)] px-2 py-0.5 text-xs text-[var(--wbx-primary)]">{runningCount} 进行中</span>}
        </button>)}
      </nav>}

      {invalidBaizeMix && <p role="alert" className="wb-notice">发薪平台资料仅支持独立下载，请清除其他资料选择。</p>}
      {invalidXiaoxiangMix && <p role="alert" className="wb-notice">灯塔资料仅支持独立下载，请清除其他资料选择。</p>}
      {requestError && <div role="alert" className="flex items-start gap-2 rounded-xl border border-[var(--wbx-danger-border)] bg-[var(--wbx-danger-soft)] p-3 text-sm text-[var(--wbx-danger)]"><AlertCircle size={17} className="shrink-0 mt-0.5" />{requestError}<button type="button" aria-label="关闭错误提示" className="ml-auto shrink-0" onClick={() => setRequestError('')}><XCircle size={16} /></button></div>}
      {pollError && <p role="status" className="text-xs text-[var(--wbx-warn)]">{pollError.includes('自动刷新') ? `${pollError}。` : `${pollError}，连接恢复后自动刷新。`}</p>}
      {uncertainRetry && <div role="status" className="rounded-lg bg-[var(--wbx-warn-soft)] border border-[var(--wbx-warn-border)] p-3 text-sm text-[var(--wbx-warn)]"><p>上次失败项处理结果尚未确认，请先确认原请求。</p><button type="button" className={`${smallButton} mt-2`} disabled={retryPending} onClick={() => void retrySelected()}>{retryPending ? '正在确认…' : '重新确认原分项请求'}</button></div>}

      {runs.some(run => ['waiting_login', 'waiting_manual'].includes(run.phase || '')) && <div role="status" className="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-[var(--wbx-warn-soft)] border border-[var(--wbx-warn-border)] p-3 text-sm text-[var(--wbx-warn)]"><span>有任务正在等待短信验证，请打开验证窗口输入验证码。</span><button type="button" className={smallButton} onClick={() => { selectRun(runs.find(run => ['waiting_login', 'waiting_manual'].includes(run.phase || ''))!); window.dispatchEvent(new CustomEvent('workbench:fengshen-verification')); }}>输入验证码</button></div>}
      {uncertainCreate && view === 'history' && <div role="status" className="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-[var(--wbx-warn-soft)] border border-[var(--wbx-warn-border)] p-3 text-sm text-[var(--wbx-warn)]"><span>原下载请求仍待确认，请先完成确认。</span><button type="button" className={smallButton} onClick={() => setView('create')}>返回确认原请求</button></div>}

      {(() => {
        const stageMeta = getStageHeaderMeta(taskKind === 'generate' ? 'generate' : 'download', platform, view, globalConfig);
        const reportSubmitLabel = creating
          ? '提交中…'
          : uncertainCreate
            ? '确认原请求'
            : reportMatchingRun && !TERMINAL_STATUSES.has(reportMatchingRun.status)
              ? '查看进行中任务'
              : reportCompletedMatch && duplicateApproval !== singleReportKey
                ? '查看已有文件'
                : '生成报表';
        return (
          <>
            {view === 'create' && isGenerateMode && (
              optionsError && !options ? (
                <div role="alert" className={`${panel} flex flex-wrap items-center gap-3 p-5 text-sm text-[var(--wbx-danger)]`}>
                  <AlertCircle size={17} />
                  {optionsError}
                  <button
                    type="button"
                    className={smallButton}
                    onClick={() => optionsError.includes('请刷新工作台') || optionsError.includes('账号页面已更新') ? location.reload() : setOptionVersion(version => version + 1)}
                  >
                    重新加载
                  </button>
                </div>
              ) : !options ? (
                <p role="status" className={`${panel} flex items-center gap-2 p-6 text-sm text-[var(--wbx-text-muted)]`}>
                  <Loader2 size={16} className="animate-spin" />
                  正在加载业务报表配置…
                </p>
              ) : (
                <ReportBuilder
                  singleReportMode
                  reports={availableReports}
                  selectedIds={activeReport ? [activeReport.id] : []}
                  cities={options.cities}
                  selectedCities={cities}
                  onCities={nextCities => {
                    setCities(nextCities);
                    setDuplicateApproval('');
                  }}
                  start={start}
                  end={end}
                  today={shanghaiToday()}
                  onStart={value => {
                    setStart(value);
                    setDuplicateApproval('');
                  }}
                  onEnd={value => {
                    setEnd(value);
                    setDuplicateApproval('');
                  }}
                  selectedMonths={reportActiveMonths}
                  onSelectedMonths={months => {
                    setSelectedMonths(months);
                    setDuplicateApproval('');
                  }}
                  excludeSeparation={excludeSeparation}
                  onExcludeSeparation={value => {
                    setExcludeSeparation(value);
                    setDuplicateApproval('');
                  }}
                  followupMode={followupMode}
                  onFollowupMode={value => {
                    setFollowupMode(value);
                    setDuplicateApproval('');
                  }}
                  refreshHistory={refreshHistory}
                  onRefreshHistory={value => {
                    setRefreshHistory(value);
                    setDuplicateApproval('');
                  }}
                  onOpenIssueRules={() => setIssueRulesOpen(true)}
                  orderWindowDays={activeReport?.id === 'problem' ? problemWindowDays : orderWindowDays}
                  platformStatuses={(() => {
                    const sysSet = new Set(activeReport?.systems || []);
                    const mapping: Array<{ label: string; id: 'fengshen' | 'lanorange_mdr' | 'baize' }> = [
                      { label: '风神', id: 'fengshen' },
                      { label: '新蓝橙', id: 'lanorange_mdr' },
                      { label: '商翼', id: 'baize' },
                    ];
                    return mapping
                      .filter(item => sysSet.has(item.label))
                      .map(item => ({
                        id: item.id,
                        name: item.label,
                        connected: authSnapshot.isLoggedIn(item.id),
                        onConnect: () => {
                          if (item.id === 'fengshen' && onOpenFengshenLogin) {
                            onOpenFengshenLogin(user.id);
                          } else {
                            window.dispatchEvent(new CustomEvent('workbench:connections', { detail: item.id }));
                          }
                        },
                      }));
                  })()}
                  locked={formLocked}
                  creating={creating}
                  disabled={!uncertainCreate && !reportCanSubmit}
                  submitLabel={reportSubmitLabel}
                  onSubmit={() => void startReportGeneration()}
                  uncertain={uncertainCreate}
                  onAbandonUncertain={abandonUncertainCreate}
                  duplicate={reportCompletedMatch}
                  recollect={duplicateApproval === singleReportKey}
                  onRecollect={checked => setDuplicateApproval(checked ? singleReportKey : '')}
                  recentRuns={
                    activeReport?.id === 'problem'
                      ? runs
                          .filter(
                            run =>
                              run.datasets.includes('problem') &&
                              inferTaskKind(run.datasets) === 'generate',
                          )
                          .slice(0, 5)
                          .map(run => {
                            const runStatus = statusInfo(run.status);
                            const readyFiles = run.files || [];
                            const totalBytes = readyFiles.reduce((sum, f) => sum + (f.bytes || 0), 0);
                            const isActiveRun = !TERMINAL_STATUSES.has(run.status.toLowerCase());
                            return {
                              id: run.id,
                              cities: run.cities || [],
                              start: run.start || '',
                              end: run.end || '',
                              createdText: displayTime(run.created_at) || '刚刚',
                              statusLabel: isActiveRun
                                ? `${runStatus.label} ${Math.round(run.progress || 0)}%`
                                : runStatus.label,
                              statusTone: isActiveRun
                                ? 'running'
                                : ['done', 'completed'].includes(run.status.toLowerCase())
                                  ? 'done'
                                  : ['error', 'failed', 'interrupted'].includes(run.status.toLowerCase())
                                    ? 'error'
                                    : 'neutral',
                              fileCount: readyFiles.length,
                              fileSizeText: totalBytes > 0 ? formatSize(totalBytes) : '',
                              canDirectDownload: readyFiles.length === 1,
                              onDownload:
                                readyFiles.length === 1 && readyFiles[0]
                                  ? () => {
                                      const f = readyFiles[0];
                                      void downloadOutput(
                                        `${API_ROOT}/runs/${run.id}/files/${f.id}`,
                                        workspaceId,
                                        f.name,
                                        apiRef.current,
                                      ).catch(err =>
                                        setRequestError(
                                          err instanceof Error ? err.message : '文件领取失败，请重试',
                                        ),
                                      );
                                    }
                                  : undefined,
                              onInspect: () => selectRun(run),
                              onReuse: () => prefillFromRun(run),
                            };
                          })
                      : undefined
                  }
                  onOpenTaskCenter={() => setView('history')}
                  refreshing={optionsLoading}
                  onRefreshCities={() => setOptionVersion(version => version + 1)}
                  autoJumpTaskCenter={autoJumpTaskCenter}
                  onAutoJumpTaskCenterChange={onAutoJumpTaskCenterChange}
                />
              )
            )}
            {view === 'create' && !isGenerateMode && <>
            <section ref={downloadWorkbenchRef} className={`${panel} wb-task-form wb-download-workbench wbx-route-stage`} aria-label="新建下载配置">
          {optionsError && !options ? <div role="alert" className="flex flex-wrap items-center gap-3 p-5 text-sm text-[var(--wbx-danger)]"><AlertCircle size={17} />{optionsError}<button className={smallButton} onClick={() => optionsError.includes('请刷新工作台') || optionsError.includes('账号页面已更新') ? location.reload() : setOptionVersion(version => version + 1)}>重新加载</button></div>
            : !options ? <p role="status" className="flex items-center gap-2 p-6 text-sm text-[var(--wbx-text-muted)]"><Loader2 size={16} className="animate-spin" />正在加载下载选项…</p>
            : <>
              {optionsError && <p role="alert" className="wb-full-span flex items-center gap-2 border-b border-[var(--wbx-warn-border)] bg-[var(--wbx-warn-soft)] px-4 py-3 text-xs text-[var(--wbx-warn)] sm:px-6"><AlertCircle size={14} />城市清单刷新失败，仍显示上次结果：{optionsError}</p>}
              {/* @wbx:collection-main-start */}
              <div className="wb-download-main wbx-collection">
                {platform ? (
                  !hideNavigation && (
                    <div className="wbx-dc-tabs" role="tablist" aria-label="四大采集平台切换">
                      {DOWNLOAD_PLATFORMS.map(p => {
                        const isPlatActive = activePlatform === p.id;
                        const platSelectedCount = groupedByPlatform[p.id].length;
                        const PlatIcon =
                          p.id === 'fengshen'
                            ? Compass
                            : p.id === 'lanorange_mdr'
                              ? Building2
                              : p.id === 'payout'
                                ? UsersRound
                                : Radar;
                        return (
                          <button
                            key={p.id}
                            type="button"
                            role="tab"
                            aria-selected={isPlatActive}
                            disabled={formLocked}
                            onClick={() => onSelectPlatform?.(p.id)}
                            className={`wbx-dc-tab is-${p.id}${isPlatActive ? ' is-active' : ''}${platSelectedCount > 0 ? ' has-selection' : ''}`}
                          >
                            <PlatIcon size={14.5} className="wbx-dc-tab__icon" aria-hidden="true" />
                            <span className="wbx-dc-tab__name">
                              {resolveSubmoduleLabel(`platform:${p.id}`, p.navLabel, globalConfig)}
                            </span>
                            {platSelectedCount > 0 && (
                              <span className="wbx-dc-tab__count tabular-nums" title={`该平台已选 ${platSelectedCount} 项`}>
                                {platSelectedCount}
                              </span>
                            )}
                          </button>
                        );
                      })}
                    </div>
                  )
                ) : (
                  <div className="wb-system-overview-bar mb-4" role="group" aria-label="四大系统数据源切换">
                    <div className="wb-row">
                      <button
                        type="button"
                        aria-pressed={systemFilter === 'all'}
                        onClick={() => setSystemFilter('all')}
                        className={`wb-system-filter-btn ${systemFilter === 'all' ? 'is-active' : ''}`}
                      >
                        全部系统
                      </button>
                      {SYSTEM_META.map(sys => {
                        const isSelectableGroup = sys.key === 'fengshen' || sys.key === 'lanorange_mdr' || sys.key === 'baize' || sys.key === 'xiaoxiang';
                        const count = isSelectableGroup
                          ? datasets.filter(id => datasetGroup(id) === sys.key).length
                          : 0;
                        if (isSelectableGroup) {
                          return (
                            <button
                              key={sys.key}
                              type="button"
                              aria-pressed={systemFilter === sys.key}
                              title={`${sys.label}（${sys.businessLine}）：${sys.description}`}
                              onClick={() => setSystemFilter(prev => prev === sys.key ? 'all' : sys.key as 'fengshen' | 'lanorange_mdr' | 'baize' | 'xiaoxiang')}
                              className={`wb-system-filter-btn ${systemFilter === sys.key ? 'is-active' : ''}`}
                            >
                              <span>{sys.label}</span>
                              {count > 0 && <small className="wb-system-count">{count}</small>}
                            </button>
                          );
                        }
                        return (
                          <span
                            key={sys.key}
                            title={`${sys.label}（${sys.businessLine}）：${sys.description}`}
                            className={`wb-system-filter-tag ${sys.planned ? 'is-planned' : ''}`}
                          >
                            <span>{sys.label}</span>
                            <small>手动上传</small>
                          </span>
                        );
                      })}
                    </div>
                  </div>
                )}

                {/* STEP 01 & 02: 城市 + 日期（默认常驻展开，排在选择资料之前） */}
                {platform === 'payout' ? null : (() => {
                  const showCityStep = dynamicScopeReq.needsCity || !dynamicScopeReq.hasSelection;
                  const showDateStep = dynamicScopeReq.needsDate || !dynamicScopeReq.hasSelection;
                  return (
                  <>
                    {/* @wbx:steps2-start 02 组：城市 + 账期同排（≥1280 两列） */}
                    <div className={`wbx-steps2${showCityStep && showDateStep ? ' is-pair' : ''}`}>
                    {showCityStep && (
                      <fieldset id="step-01-cities" aria-labelledby="download-cities-label" className={`wbx-card wbx-step transition-all duration-300 ${pulsingStep === 'cities' ? 'wb-field-pulse-highlight' : ''}`}>
                        <div className="wb-step-card-header">
                          <div className="wb-step-badge">
                            <span className="wb-step-number">01</span>
                            <span id="download-cities-label" className="wb-step-title">城市</span>
                            <span className="wb-step-count-pill tabular-nums">
                              {xiaoxiangOnly && cities.length === 0
                                ? `默认账号全量（已选 0 / ${selectableCities.length}）`
                                : `已选 ${cities.length} / ${selectableCities.length}`}
                            </span>
                            {(optionsLoading || ((platform === 'lanorange_mdr' || mdrOnly) && stationDirectory.data?.status === 'loading')) && (
                              <span className="text-xs text-[var(--wbx-primary)] flex items-center gap-1"><Loader2 size={12} className="animate-spin" />同步中</span>
                            )}
                          </div>

                          <div className="wb-inline-city-toolbar flex-wrap">
                            <>
                                <button
                                  type="button"
                                  className="wb-city-preset-btn"
                                  disabled={formLocked || !selectableCities.length}
                                  onClick={() => setCities(cities.length === selectableCities.length ? [] : selectableCities.map(c => c.name))}
                                >
                                  {cities.length === selectableCities.length && cities.length ? '清空城市' : '全选城市'}
                                </button>
                                {cities.length > 0 && cities.length < selectableCities.length && (
                                  <button
                                    type="button"
                                    className="wb-city-preset-btn"
                                    disabled={formLocked}
                                    onClick={() => setCities([])}
                                  >
                                    清空城市
                                  </button>
                                )}
                                <span className="wbx-toolbar-sep" aria-hidden="true" />
                                {(!platform || platform === 'fengshen' || platform === 'xiaoxiang' || platform === 'lanorange_mdr') && (
                                  <>
                                    <span className="wbx-sync-time tabular-nums" title="城市与站点目录最近一次后台同步时间">
                                      {directorySyncTimeText}
                                    </span>
                                    <button
                                      type="button"
                                      className="wb-city-preset-btn"
                                      disabled={formLocked || stationDirectory.data?.status === 'loading'}
                                      onClick={stationDirectory.refresh}
                                      title="从平台重新读取城市下属站点目录"
                                    >
                                      {stationDirectory.data?.status === 'loading' ? '站点同步中…' : '刷新站点数'}
                                    </button>
                                  </>
                                )}
                                {(!platform || platform === 'fengshen') && (
                                  <button
                                    type="button"
                                    className="wb-city-preset-btn wbx-snapshot-btn"
                                    disabled={formLocked || !selectableCities.length}
                                    title="全选城市、仅勾选骑手信息、日期设为今天，一次导出全部城市当前骑手信息快照（不会复用历史数据）。"
                                    onClick={() => {
                                      setCities(selectableCities.map(c => c.name));
                                      setDatasets(prev => [...prev.filter(id => !moduleAcceptsDataset(id, 'fengshen')), 'rider_info']);
                                      setSelectedMonths([]);
                                      setStart(shanghaiToday());
                                      setEnd(shanghaiToday());
                                      if (!platform) setSystemFilter('fengshen');
                                    }}
                                  >
                                    全城快照
                                  </button>
                                )}
                              </>
                          </div>
                        </div>

                        <>
                            {(platform === 'lanorange_mdr' || mdrOnly) && availableMdrProjects.length > 0 && (
                              <div className="wb-station-scope-bar mb-3" role="group" aria-label="项目名称筛选">
                                <span className="wb-station-scope-label">项目名称：</span>
                                <div className="wb-station-radio-group flex-wrap">
                                  {availableMdrProjects.map(project => {
                                    const active = mdrSelectedProjects.includes(project.name);
                                    return (
                                      <button
                                        key={project.name}
                                        type="button"
                                        disabled={formLocked}
                                        aria-pressed={active}
                                        onClick={() => {
                                          setMdrSelectedProjects(prev => {
                                            if (prev.includes(project.name)) {
                                              const next = prev.filter(item => item !== project.name);
                                              return next.length > 0 ? next : prev;
                                            }
                                            return [...prev, project.name];
                                          });
                                        }}
                                        className={`wb-city-preset-btn ${active ? 'is-active' : ''}`}
                                      >
                                        {project.name}
                                      </button>
                                    );
                                  })}
                                </div>
                              </div>
                            )}
                            <div className="wb-inline-city-grid" role="group" aria-label="处理城市列表">
                              {displayedCities.map(city => {
                                const selected = !city.disabled && cities.includes(city.name);
                                const lookupKey = platform === 'xiaoxiang' ? city.name : city.id;
                                const cityStations = !city.disabled
                                  ? getCityStations(stationDirectory.data, lookupKey, mdrActiveProjectFilter)
                                  : [];
                                const stationNamesText = cityStations.map(item => item.shortName).join('，');
                                return (
                                  <HoverDetailCard
                                    key={city.id}
                                    title={city.name}
                                    badge={cityStations.length > 0 ? `${cityStations.length} 站` : undefined}
                                    badgeTone="primary"
                                    body={cityStations.length > 0 ? stationNamesText : undefined}
                                    disabled={cityStations.length === 0}
                                    maxWidth={340}
                                  >
                                    <button
                                      type="button"
                                      disabled={formLocked || city.disabled}
                                      title={city.disabled ? city.note : undefined}
                                      aria-pressed={selected}
                                      onClick={() => toggle(city.name, cities, setCities)}
                                      className={`wb-inline-city-chip ${selected ? 'is-selected' : ''} ${city.disabled ? 'is-disabled' : ''}`}
                                    >
                                      <span className="wb-city-check-box" aria-hidden="true">
                                        {selected && '✓'}
                                      </span>
                                      <span className="wb-city-chip-name">{city.name}</span>
                                      <span className="wb-city-status">
                                        {city.disabled ? (
                                          <span className="wb-city-disabled-badge">{city.note || '下架'}</span>
                                        ) : (
                                          <CityStationCount
                                            directory={stationDirectory.data}
                                            city={lookupKey}
                                            projectFilter={mdrActiveProjectFilter}
                                          />
                                        )}
                                      </span>
                                    </button>
                                  </HoverDetailCard>
                                );
                              })}
                            </div>
                            {xiaoxiangOnly && (
                              <div className="wb-city-count-note">
                                <small>灯塔资料按当前登录账号及已授权站点全量导出；城市选择仅用于核对真实城市与站点范围，不改变导出范围。</small>
                              </div>
                            )}
                            {hasAbnormalRiders && !abnormalRidersOnly && (
                              <div className="wb-city-count-note">
                                <small>同时包含「异常名单」，提交时该报表将自动按全部授权城市全量生成。</small>
                              </div>
                            )}
                            {!selectableCities.length && (
                              <p className="wb-notice mt-3">
                                {platform === 'lanorange_mdr' || mdrOnly
                                  ? (stationDirectory.data?.status === 'loading' || stationDirectory.data?.status === 'syncing'
                                      ? '正在同步新蓝橙授权城市与站点数量…'
                                      : (((stationDirectory.data?.cities?.length ?? 0) > 0 || (options?.mdr_cities?.length ?? 0) > 0)
                                          ? '当前所选项目无授权城市，请切换项目筛选。'
                                          : stationDirectory.data?.status === 'ready'
                                            ? '当前新蓝橙账号暂无已授权城市，请确认平台权限或切换账号。'
                                            : '请先登录新蓝橙账号，登录后将自动加载当前账号真实授权城市与站点数量。'))
                                  : platform === 'xiaoxiang' || xiaoxiangOnly
                                    ? (stationDirectory.data?.status === 'loading' || stationDirectory.data?.status === 'syncing'
                                        ? '正在同步小象灯塔授权城市与站点数量…'
                                        : '请先登录小象灯塔账号，登录后将自动加载当前账号真实授权城市与站点数量。')
                                    : (stationDirectory.data?.status === 'loading' || stationDirectory.data?.status === 'syncing'
                                        ? '正在同步风神授权城市与站点数量…'
                                        : '请先登录风神账号，登录后将自动加载当前账号真实授权城市与站点数量。')}
                              </p>
                            )}
                            {(stationDirectory.error || stationDirectory.data?.message) && (
                              <div className="wb-city-count-note">
                                <small className="wb-error">{stationDirectory.error || stationDirectory.data?.message}</small>
                              </div>
                            )}
                          </>

                        {dynamicScopeReq.needsSeparationRule && (
                          <div className="wb-station-scope-bar" role="group" aria-label="站点范围规则">
                            <span className="wb-station-scope-label">站点范围：</span>
                            <div className="wb-station-radio-group">
                              <button
                                type="button"
                                disabled={formLocked}
                                aria-pressed={excludeSeparation}
                                onClick={() => setExcludeSeparation(true)}
                                className={`wb-station-radio-btn ${excludeSeparation ? 'is-active' : ''}`}
                              >
                                <span className="wb-radio-dot" aria-hidden="true" />
                                <span>排除取分离站点</span>
                              </button>
                              <button
                                type="button"
                                disabled={formLocked}
                                aria-pressed={!excludeSeparation}
                                onClick={() => setExcludeSeparation(false)}
                                className={`wb-station-radio-btn ${!excludeSeparation ? 'is-active' : ''}`}
                              >
                                <span className="wb-radio-dot" aria-hidden="true" />
                                <span>全部站点（含取分离）</span>
                              </button>
                            </div>
                            <label className="sr-only">
                              <input
                                type="checkbox"
                                aria-label="排除取分离站点"
                                checked={excludeSeparation}
                                disabled={formLocked}
                                onChange={event => setExcludeSeparation(event.target.checked)}
                              />
                              <span>排除取分离站点</span>
                            </label>
                          </div>
                        )}

                        {!showDateStep && dynamicScopeReq.autoScopeBadge && (
                          <div className="wb-baize-inline-banner mt-3" role="status">
                            <div className="wb-baize-banner-pill">
                              <span className="wb-city-check-box shrink-0" aria-hidden="true">✓</span>
                              <span className="wb-baize-banner-title">{dynamicScopeReq.autoScopeBadge}</span>
                            </div>
                            <span className="wb-baize-banner-desc">{dynamicScopeReq.autoScopeDesc}</span>
                          </div>
                        )}
                      </fieldset>
                    )}

                    {showDateStep && (
                      <fieldset id="step-02-period" aria-labelledby="download-dates-label" className={`wbx-card wbx-step wbx-date-step transition-all duration-300 ${pulsingStep === 'period' ? 'wb-field-pulse-highlight' : ''}`}>
                        <legend className="sr-only">下载日期</legend>
                        {(() => {
                          const isCustomDateRange = activeSelectedMonths.length === 0 && validDates;
                          return (
                            <>
                              <div className="wb-step-card-header wbx-date-step__header">
                                <div className="wb-step-badge">
                                  <span className="wb-step-number">{showCityStep ? '02' : '01'}</span>
                                  <p id="download-dates-label" className="wb-step-title m-0">
                                    日期
                                  </p>
                                  {xiaoxiangAllDatesActive ? (
                                    <span className="wb-step-count-pill tabular-nums">
                                      近12个月全量
                                    </span>
                                  ) : invitationAllMonthsActive ? (
                                    <span className="wb-step-count-pill tabular-nums">
                                      全部月份（按发放月分列）
                                    </span>
                                  ) : activeSelectedMonths.length === 1 ? (
                                    <span className="wb-step-count-pill tabular-nums">
                                      已选 {activeSelectedMonths[0]}
                                    </span>
                                  ) : validDates ? (
                                    <span className="wb-step-count-pill tabular-nums">
                                      自定义 · {start} ~ {end.slice(5)}
                                    </span>
                                  ) : null}
                                </div>
                                <div className="wbx-date-step__tools">
                                  {!mdrOnly && !xiaoxiangAllDatesActive && !invitationAllMonthsActive && (
                                    <WorkbenchDatePicker
                                      mode="range"
                                      compact
                                      align="right"
                                      prefixLabel="自定义区间"
                                      activeHighlight={isCustomDateRange}
                                      ariaLabel="按日期范围筛选"
                                      placeholder="选择起止日期"
                                      value={start}
                                      rangeStart={start}
                                      rangeEnd={end}
                                      min={hasAttendance ? attendanceFirst : xiaoxiangOnly ? xiaoxiangFirst : undefined}
                                      max={maxSelectableDate}
                                      today={todayStr}
                                      disabled={formLocked}
                                      onChange={nextDate => {
                                        setXiaoxiangAllDates(false);
                                        if (invitationOrActivityOnly) setInvitationAllMonths(false);
                                        setSelectedMonths([]);
                                        setStart(nextDate);
                                        setEnd(nextDate);
                                        setLanorangeMonths([nextDate.slice(0, 7)]);
                                        setDuplicateApproval('');
                                      }}
                                      onRangeChange={(nextStart, nextEnd) => {
                                        setXiaoxiangAllDates(false);
                                        if (invitationOrActivityOnly) setInvitationAllMonths(false);
                                        setSelectedMonths([]);
                                        setStart(nextStart);
                                        setEnd(nextEnd);
                                        setLanorangeMonths([nextStart.slice(0, 7)]);
                                        setDuplicateApproval('');
                                      }}
                                    />
                                  )}
                                  {invitationOrActivityOnly && (
                                    <label className={`wbx-date-all-toggle${invitationAllMonthsActive ? ' is-active' : ''}`}>
                                      <input
                                        type="checkbox"
                                        checked={invitationAllMonthsActive}
                                        disabled={formLocked}
                                        onChange={event => {
                                          setInvitationAllMonths(event.target.checked);
                                          setDuplicateApproval('');
                                          setRequestError('');
                                        }}
                                      />
                                      <span>导出全部月份</span>
                                    </label>
                                  )}
                                  {xiaoxiangDated && (
                                    <label className={`wbx-date-all-toggle${xiaoxiangAllDatesActive ? ' is-active' : ''}`}>
                                      <input
                                        type="checkbox"
                                        checked={xiaoxiangAllDatesActive}
                                        disabled={formLocked}
                                        onChange={event => toggleXiaoxiangAllDates(event.target.checked)}
                                      />
                                      <span>不限日期（近12个月）</span>
                                    </label>
                                  )}
                                </div>
                              </div>
                            </>
                          );
                        })()}

                        {!xiaoxiangAllDatesActive && (
                          <div
                            className={`wb-month-grid-3 wbx-month-matrix${priceMonthOptions.length > 6 ? ' is-grid-12' : ' is-short'}`}
                            role="radiogroup"
                            aria-label="日期月份列表（单选）"
                          >
                          {priceMonthOptions.map(month => {
                            const monthRange = computeMonthSelectionRange(month, todayStr, { capAtYesterday: !waybillOnly });
                            const invalidSpan = monthRange.start > monthRange.end;
                            const monthDisabled = formLocked || invalidSpan || (hasAttendance && (monthRange.end < attendanceFirst || monthRange.start > attendanceLast));
                            const expectedStart = hasAttendance && monthRange.start < attendanceFirst ? attendanceFirst : monthRange.start;
                            const expectedEnd = hasAttendance && monthRange.end > attendanceLast ? attendanceLast : monthRange.end;
                            const selected = !monthDisabled && !invitationAllMonthsActive && activeSelectedMonths.includes(month);
                            const spanDays = !invalidSpan ? (computeDateRangeSpanDays(expectedStart, expectedEnd) ?? 0) : 0;
                            const tipBody = invalidSpan
                              ? '本月暂无昨日及更早的可采集数据'
                              : monthDisabled && hasAttendance
                                ? '骑手出勤仅支持近 90 天且早于今天的日期'
                                : `日期范围：${expectedStart} 至 ${expectedEnd}`;
                            return (
                              <HoverDetailCard
                                key={month}
                                title={month}
                                badge={spanDays > 0 ? `共 ${spanDays} 天` : '不可选'}
                                badgeTone={monthDisabled ? 'neutral' : 'primary'}
                                body={tipBody}
                                maxWidth={260}
                              >
                                <button
                                  type="button"
                                  role="radio"
                                  disabled={monthDisabled}
                                  aria-checked={selected}
                                  onClick={() => applyMonthSelection(month)}
                                  className={`wb-month-card-3 wbx-month-pill tabular-nums ${selected ? 'is-selected' : ''} ${monthDisabled ? 'is-disabled' : ''}`}
                                >
                                  <span className="wb-month-card-title">{month}</span>
                                </button>
                              </HoverDetailCard>
                            );
                          })}
                          </div>
                        )}
                        {invitationAllMonthsActive && (
                          <div className="wb-baize-inline-banner mt-3" role="status">
                            <div className="wb-baize-banner-pill">
                              <span className="wb-city-check-box shrink-0" aria-hidden="true">✓</span>
                              <span className="wb-baize-banner-title">导出全部月份（默认）</span>
                            </div>
                            <span className="wb-baize-banner-desc">
                              默认导出全部月份全量明细（线上拉新含 30 列邀请记录、25 列独立拉新考核进度、全月 UB 1:1 风神线上拉线及骑手详情明细）；点击上方任意月份可一键切换为按月筛选。
                            </span>
                          </div>
                        )}
                        {xiaoxiangAllDatesActive && (
                          <div className="wb-baize-inline-banner mt-3" role="status">
                            <div className="wb-baize-banner-pill">
                              <span className="wb-city-check-box shrink-0" aria-hidden="true">✓</span>
                              <span className="wb-baize-banner-title">近12个月全量</span>
                            </div>
                            <span className="wb-baize-banner-desc">
                              {xiaoxiangFirst} 至 {dailyDate}，系统自动逐日抓取并合并，每类资料输出一个文件。
                            </span>
                          </div>
                        )}
                        {isMultiBatchMonthSubmit && (
                          <p className="mt-2.5 text-xs leading-relaxed text-[var(--wbx-primary)]">
                            {xiaoxiangDated
                              ? `已多选 ${activeSelectedMonths.length} 个月（灯塔单批上限 31 天），提交后将自动拆分为 ${monthRunChunks.length} 个下载任务依次执行。`
                              : `所选月份非连续区间，提交后将自动拆分为 ${monthRunChunks.length} 个下载任务（${monthRunChunks.map(c => c.months.join(' ~ ')).join('、')}）依次执行。`}
                          </p>
                        )}

                        {!validDates && <p role="alert" className="mt-2.5 text-xs text-[var(--wbx-danger)]">开始日期不能晚于结束日期，请选择有效日期。</p>}
                        {xiaoxiangOnly && !xiaoxiangAllDatesActive && activeSelectedMonths.length === 0 && validDates && !xiaoxiangDateValid && <p role="alert" className="mt-2.5 text-xs text-[var(--wbx-danger)]">灯塔资料只能选择昨天及更早的日期，且区间最长31天。</p>}
                        {monthPreview.length > 0 && <p className="mt-2.5 text-xs leading-relaxed text-[var(--wbx-primary)]">整月资料自动下载：{monthPreview.join('、')}。</p>}
                        {activeDatasets.includes('delivery_waybill') && (
                          <div className="wb-date-rule-bar">
                            {activeDatasets.includes('delivery_waybill') && (
                              <label className="flex items-center gap-1.5 cursor-pointer text-[var(--wbx-text-muted)]">
                                <input
                                  type="checkbox"
                                  aria-label="运单全城送筛选"
                                  checked={waybillAllCitySend}
                                  disabled={formLocked}
                                  onChange={event => setWaybillAllCitySend(event.target.checked)}
                                  className="accent-sky-700 h-3.5 w-3.5 rounded border-[var(--wbx-border-strong)]"
                                />
                                <span>全城送 <span className="font-normal text-[var(--wbx-text-subtle)]">（仅导出配送标品为全城送的运单）</span></span>
                              </label>
                            )}
                            {activeDatasets.includes('delivery_waybill') && <span className="font-normal text-[var(--wbx-text-subtle)]">运单数据按运单终态时间筛选（当日仅含已完成运单）</span>}
                          </div>
                        )}
                        {orderWindowWarning && <p role="alert" className="mt-3 rounded-lg bg-[var(--wbx-warn-soft)] border border-[var(--wbx-warn-border)] p-3 text-xs text-[var(--wbx-warn)]">欺诈单仅支持最近 {orderWindowDays} 天（{earliestOrder} 至 {dailyDate}），请调整日期或取消该资料。</p>}
                      </fieldset>
                    )}
                    </div>
                    {/* @wbx:steps2-end */}
                  </>
                  );
                })()}

                {/* STEP 03: 选择资料 */}
                {platform === 'payout' ? (
                  <fieldset id="step-01-datasets" aria-labelledby="download-datasets-label" className={`wbx-card wbx-step transition-all duration-300 ${pulsingStep === 'datasets' ? 'wb-field-pulse-highlight' : ''}`}>
                    <div className="wb-step-card-header">
                      <div className="wb-step-badge">
                        <span className="wb-step-number">01</span>
                        {!platform && <span className="wb-sys-badge is-baize">发薪</span>}
                        <span id="download-datasets-label" className="wb-step-title">选择资料</span>
                        <span className="wb-step-count-pill tabular-nums">已选 {groupedByPlatform.payout.length} / 1 平台</span>
                      </div>
                      <button
                        type="button"
                        disabled={formLocked}
                        onClick={() =>
                          setDatasets(prev =>
                            prev.includes('baize_employees')
                              ? prev.filter(id => id !== 'baize_employees')
                              : [...prev.filter(id => !isPayoutPlatform(id)), 'baize_employees'],
                          )
                        }
                        className={`wb-city-preset-btn ${baizeOnly ? 'is-active' : ''}`}
                      >
                        {baizeOnly ? '取消选择' : '选择白泽商翼'}
                      </button>
                    </div>

                    <div className="wb-payout-cards-grid wb-payout-cards-grid--single" role="group" aria-label="发薪数据源卡片">
                      {([
                        {
                          datasetId: 'baize_employees',
                          authKey: 'baize',
                          title: '白泽商翼 · 员工原表',
                          systemName: '商翼系统（全城市统一发薪平台）',
                          scopeText: '全部授权站点（在职 + 离职全量）',
                          fieldsText: '工号、姓名、身份证号、所属站点、入离职日期与状态',
                          usageText: '独立归档员工原始总表，全城市支付绑定与异常跟进均统一关联白泽商翼',
                          Icon: UsersRound,
                        },
                      ] as const).map(source => {
                        const selected = datasets.includes(source.datasetId);
                        const authRaw = payoutAuthStatuses[source.authKey] || {};
                        const authBadge = getPlatformCardBadge(authRaw);
                        return (
                          <div
                            key={source.datasetId}
                            role="checkbox"
                            aria-checked={selected}
                            tabIndex={formLocked ? -1 : 0}
                            onClick={() => {
                              if (!formLocked) {
                                setDatasets(values => toggleCrossPlatformDataset(values, source.datasetId));
                              }
                            }}
                            onKeyDown={event => {
                              if (!formLocked && (event.key === ' ' || event.key === 'Enter')) {
                                event.preventDefault();
                                setDatasets(values => toggleCrossPlatformDataset(values, source.datasetId));
                              }
                            }}
                            className={`wb-payout-source-card ${selected ? 'is-selected' : ''} ${formLocked ? 'is-disabled' : ''}`}
                          >
                            <div className="wb-payout-card-head">
                              <div className="wb-payout-card-title-wrap">
                                <span className={`wb-payout-check ${selected ? 'is-checked' : ''}`} aria-hidden="true">
                                  {selected ? '✓' : ''}
                                </span>
                                <div className="min-w-0">
                                  <h3 className="wb-payout-card-title">{source.title}</h3>
                                  <span className="wb-payout-card-sub">{source.systemName}</span>
                                </div>
                              </div>
                              <div className="wb-payout-card-auth">
                                <span className={`wb-status-badge is-${authBadge.tone}`}>
                                  <span className={`wb-dot ${authBadge.tone === 'ready' ? 'ready' : authBadge.tone === 'warn' ? 'offline' : authBadge.tone === 'busy' ? 'busy' : ''}`} />
                                  <span>{authBadge.label}</span>
                                </span>
                                <button
                                  type="button"
                                  className="wb-payout-auth-btn"
                                  onClick={event => {
                                    event.stopPropagation();
                                    window.dispatchEvent(new CustomEvent('workbench:connections'));
                                  }}
                                >
                                  管理登录
                                </button>
                              </div>
                            </div>

                            <dl className="wb-payout-spec-list">
                              <div className="wb-payout-spec-row">
                                <dt>采集范围</dt>
                                <dd>{source.scopeText}</dd>
                              </div>
                              <div className="wb-payout-spec-row">
                                <dt>导出字段</dt>
                                <dd>{source.fieldsText}</dd>
                              </div>
                              <div className="wb-payout-spec-row">
                                <dt>核算用途</dt>
                                <dd>{source.usageText}</dd>
                              </div>
                            </dl>
                          </div>
                        );
                      })}
                    </div>
                    <div className="wb-payout-scope-note" role="note">
                      <span className="wb-payout-scope-note__badge">全量实时快照</span>
                      <span>发薪数据源自动按全站全城实时直采并独立归档，无需额外配置处理城市或业务账期。</span>
                    </div>
                  </fieldset>
                ) : (
                  <fieldset id="step-01-datasets" aria-labelledby="download-datasets-label" className={`wbx-card wbx-step transition-all duration-300 ${pulsingStep === 'datasets' ? 'wb-field-pulse-highlight' : ''}`}>
                    {!platform && (
                      <div className="wb-step-card-header">
                        <div className="wb-step-badge">
                          <span className="wb-step-number">
                            {(dynamicScopeReq.needsCity || !dynamicScopeReq.hasSelection) && (dynamicScopeReq.needsDate || !dynamicScopeReq.hasSelection)
                              ? '03'
                              : (dynamicScopeReq.needsCity || dynamicScopeReq.needsDate || !dynamicScopeReq.hasSelection)
                                ? '02'
                                : '01'}
                          </span>
                          <span id="download-datasets-label" className="wb-step-title">选择资料</span>
                          <span className="wb-step-count-pill">已选 {datasets.length}</span>
                        </div>
                      </div>
                    )}

                    {(['fengshen', 'lanorange', 'lanorange_mdr', 'baize', 'xiaoxiang'] as const).filter(group => platform ? group === platform : systemFilter === 'all' || systemFilter === group).map(group => {
                      const filteredDatasets = visibleDatasets.filter(value =>
                        group === 'fengshen'
                          ? moduleAcceptsDataset(value.id, 'fengshen')
                          : group === 'lanorange_mdr'
                            ? moduleAcceptsDataset(value.id, 'lanorange_mdr')
                            : group === 'xiaoxiang'
                              ? moduleAcceptsDataset(value.id, 'xiaoxiang')
                              : !isGenerator(value.id) && datasetGroup(value.id) === group,
                      );
                      const displayedDatasets = filteredDatasets;
                      const ids = displayedDatasets.map(value => value.id);
                      const allSelected = ids.length > 0 && ids.every(id => datasets.includes(id));
                      const selectedCount = datasets.filter(id =>
                        group === 'fengshen'
                          ? moduleAcceptsDataset(id, 'fengshen')
                          : group === 'lanorange_mdr'
                            ? moduleAcceptsDataset(id, 'lanorange_mdr')
                            : datasetGroup(id) === group,
                      ).length;
                      return (
                        <div key={group} className="wb-source-group">
                          <div className={platform ? 'wb-step-card-header' : 'wb-source-header'}>
                            <div className={platform ? 'wb-step-badge' : 'wb-source-title'}>
                              {platform && (
                                <span className="wb-step-number">
                                  {(dynamicScopeReq.needsCity || !dynamicScopeReq.hasSelection) && (dynamicScopeReq.needsDate || !dynamicScopeReq.hasSelection)
                                    ? '03'
                                    : (dynamicScopeReq.needsCity || dynamicScopeReq.needsDate || !dynamicScopeReq.hasSelection)
                                      ? '02'
                                      : '01'}
                                </span>
                              )}
                              {!platform && (
                                <span className={`wb-sys-badge is-${group}`}>{group === 'baize' ? '商翼' : group === 'xiaoxiang' ? '灯塔' : group === 'lanorange_mdr' ? '蓝橙' : '风神'}</span>
                              )}
                              <span id={platform ? 'download-datasets-label' : undefined} className={platform ? 'wb-step-title' : ''}>
                                {platform
                                  ? '选择资料'
                                  : group === 'baize'
                                    ? '选择资料 · 商翼员工资料'
                                    : group === 'xiaoxiang'
                                      ? '选择资料 · 灯塔资料'
                                      : group === 'lanorange_mdr'
                                        ? '选择资料 · 蓝橙资料'
                                        : '选择资料 · 风神资料'}
                              </span>
                              <span className="wb-step-count-pill tabular-nums">已选 {selectedCount} / {filteredDatasets.length}</span>
                            </div>
                            {group !== 'baize' && (
                              <div className="wbx-step-header-actions">
                                <button
                                  type="button"
                                  disabled={formLocked || !ids.length}
                                  className="wb-city-preset-btn"
                                  onClick={() => {
                                    setDatasets(
                                      allSelected
                                        ? datasets.filter(id => !ids.includes(id))
                                        : platform
                                          ? [...new Set([...datasets, ...ids])]
                                          : group === 'xiaoxiang'
                                            ? ids
                                            : [...new Set([...datasets.filter(id => !isPayoutPlatform(id) && !isXiaoxiang(id)), ...ids])],
                                    );
                                    if (!allSelected && ids.includes('attendance_detail')) {
                                      if (end > attendanceLast) setEnd(attendanceLast);
                                      if (start > attendanceLast) setStart(attendanceLast);
                                      if (start < attendanceFirst) setStart(attendanceFirst);
                                    }
                                  }}
                                >
                                  {allSelected ? '清空本组' : '全选本组'}
                                </button>
                              </div>
                            )}
                          </div>
                          {(() => {
                            const renderDatasetCard = (dataset: { id: string; label: string }) => {
                              const selected = datasets.includes(dataset.id);
                              const cardMeta = getDatasetCardMeta(dataset.id, dataset.label, globalConfig);
                              const showExceptionTag = Boolean(cardMeta.scopeTag);
                              const hasCustomDesc = Boolean(globalConfig.dataset_overrides[dataset.id]?.desc?.trim());
                              const descText = hasCustomDesc
                                ? cardMeta.desc
                                : group === 'baize'
                                  ? '含员工工号、姓名、身份证号、所属站点、入离职日期及当前在职状态，导出全站原始档案并独立归档'
                                  : cardMeta.desc;
                              const handleToggle = () => {
                                setDatasets(values =>
                                  platform ? toggleCrossPlatformDataset(values, dataset.id) : toggleDownloadDataset(values, dataset.id),
                                );
                                if (dataset.id === 'attendance_detail') {
                                  if (end > attendanceLast) setEnd(attendanceLast);
                                  if (start > attendanceLast) setStart(attendanceLast);
                                  if (start < attendanceFirst) setStart(attendanceFirst);
                                }
                              };

                              const badgeTone =
                                cardMeta.tone === 'monthly'
                                  ? 'month'
                                  : cardMeta.tone === 'snapshot'
                                    ? 'snapshot'
                                    : 'primary';
                              return (
                                <HoverDetailCard
                                  key={dataset.id}
                                  title={cardMeta.title}
                                  badge={showExceptionTag ? cardMeta.scopeTag : undefined}
                                  badgeTone={badgeTone}
                                  body={descText}
                                  maxWidth={300}
                                >
                                  <label
                                    className={`wbx-dc-card is-compact is-tone-${cardMeta.tone}${selected ? ' is-selected' : ''}${formLocked ? ' is-disabled' : ''}`}
                                  >
                                    <input
                                      type="checkbox"
                                      checked={selected}
                                      disabled={formLocked}
                                      onChange={handleToggle}
                                      className="wbx-dc-card__checkbox"
                                    />
                                    <span className="wbx-dc-card__title">{cardMeta.title}</span>
                                  </label>
                                </HoverDetailCard>
                              );
                            };

                            if (group === 'fengshen' || group === 'lanorange_mdr' || group === 'xiaoxiang') {
                              const rawItems = displayedDatasets.filter(item => !isGenerator(item.id));
                              const genItems = displayedDatasets.filter(item => isGenerator(item.id));
                              if (rawItems.length > 0 && genItems.length > 0) {
                                return (
                                  <div className="wbx-dc-subgroups">
                                    <div className="wbx-dc-subgroup">
                                      <div className="wbx-dc-subgroup__head">
                                        <span>原始资料下载</span>
                                        <small className="tabular-nums">{rawItems.length} 项 · 平台原始导出文件</small>
                                      </div>
                                      <div className="wbx-dc-grid">
                                        {rawItems.map(renderDatasetCard)}
                                      </div>
                                    </div>
                                    <div className="wbx-dc-subgroup">
                                      <div className="wbx-dc-subgroup__head">
                                        <span>专项成品生成</span>
                                        <small className="tabular-nums">
                                          {genItems.length} 项 · {group === 'lanorange_mdr' ? '固定全城全量汇总生成，可与原始资料同批提交' : '自动关联底层资料生成成品表，可与原始资料同批提交'}
                                        </small>
                                      </div>
                                      <div className="wbx-dc-grid">
                                        {genItems.map(renderDatasetCard)}
                                      </div>
                                      {group === 'fengshen' && activeDatasets.includes('abnormal_followup') && (
                                        <div
                                          className="mt-2.5 flex flex-wrap items-center justify-between gap-2.5 rounded-xl border border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)] px-3.5 py-2.5 text-[12px]"
                                          role="group"
                                          aria-label="异常跟进分析模式"
                                        >
                                          <div className="flex flex-wrap items-center gap-2">
                                            <span className="font-medium text-[var(--wbx-text-secondary)]">异常跟进模式：</span>
                                            <span className="text-[11.5px] text-[var(--wbx-text-muted)]">
                                              {followupMode === 'parttime'
                                                ? '仅分析发薪工具未绑与兼职无单价（仅采集支付绑定、蓝橙价格档案、蓝橙骑手档案，不下载 UB 账单与物资租用）'
                                                : '完整异常骑手跟进（采集全部 5 项关联资料）'}
                                            </span>
                                          </div>
                                          <div className="inline-flex items-center gap-1.5" role="radiogroup" aria-label="异常跟进全职与兼职模式切换">
                                            <button
                                              type="button"
                                              role="radio"
                                              aria-checked={followupMode === 'fulltime'}
                                              disabled={formLocked}
                                              onClick={() => {
                                                setFollowupMode('fulltime');
                                                setDuplicateApproval('');
                                              }}
                                              className={`wb-station-radio-btn ${followupMode === 'fulltime' ? 'is-active' : ''}`}
                                            >
                                              全职
                                            </button>
                                            <button
                                              type="button"
                                              role="radio"
                                              aria-checked={followupMode === 'parttime'}
                                              disabled={formLocked}
                                              onClick={() => {
                                                setFollowupMode('parttime');
                                                setDuplicateApproval('');
                                              }}
                                              className={`wb-station-radio-btn ${followupMode === 'parttime' ? 'is-active' : ''}`}
                                            >
                                              兼职
                                            </button>
                                          </div>
                                        </div>
                                      )}
                                    </div>
                                  </div>
                                );
                              }
                            }

                            return (
                              <div
                                className={
                                  group === 'baize'
                                    ? 'wb-baize-single-grid gap-2.5'
                                    : `wbx-dc-grid${group === 'xiaoxiang' ? ' is-two-col' : ''}`
                                }
                              >
                                {displayedDatasets.map(renderDatasetCard)}
                              </div>
                            );
                          })()}
                        </div>
                      );
                    })}
                  </fieldset>
                )}

                {platform === 'payout' && (() => {
                  const payoutRuns = runs.filter(run => run.datasets.some(isPayoutPlatform)).slice(0, 5);
                  if (payoutRuns.length === 0) return null;
                  return (
                    <section className="wbx-card wbx-step wb-payout-recent-card" aria-label="发薪平台最近采集记录">
                      <div className="wb-step-card-header">
                        <div className="wb-step-badge">
                          <History size={15} className="text-[var(--wbx-text-muted)]" />
                          <span className="wb-step-title">最近采集记录</span>
                          <span className="wb-step-count-pill tabular-nums">{payoutRuns.length} 条</span>
                        </div>
                        <button
                          type="button"
                          className="wb-city-preset-btn"
                          onClick={() => setView('history')}
                        >
                          <span>全部任务中心</span>
                          <ArrowUpRight size={13} />
                        </button>
                      </div>
                      <div className="wb-payout-recent-list">
                        {payoutRuns.map(run => {
                          const runStatus = statusInfo(run.status);
                          const readyFiles = run.files || [];
                          const firstFile = readyFiles[0];
                          const isActiveRun = !TERMINAL_STATUSES.has(run.status.toLowerCase());
                          return (
                            <div key={run.id} className="wb-payout-recent-row">
                              <div className="wb-payout-recent-main">
                                <span className="wb-payout-recent-name">
                                  {run.datasets.map(datasetLabel).join('、')}
                                </span>
                                <span className="wb-payout-recent-meta tabular-nums">
                                  {displayTime(run.created_at) || '刚刚'}
                                  {readyFiles.length > 0 ? ` · ${readyFiles.length} 份文件（${formatSize(readyFiles.reduce((s, f) => s + (f.bytes || 0), 0))}）` : ''}
                                </span>
                              </div>
                              <div className="wb-payout-recent-actions">
                                <span className={`rounded-md px-2 py-0.5 text-xs font-medium ${runStatus.color}`}>
                                  {isActiveRun ? `${runStatus.label} ${Math.round(run.progress || 0)}%` : runStatus.label}
                                </span>
                                {readyFiles.length === 1 && firstFile ? (
                                  <button
                                    type="button"
                                    className="wb-city-preset-btn"
                                    onClick={() => {
                                      void downloadOutput(`${API_ROOT}/runs/${run.id}/files/${firstFile.id}`, workspaceId, firstFile.name, apiRef.current)
                                        .catch(err => setRequestError(err instanceof Error ? err.message : '文件领取失败，请重试'));
                                    }}
                                  >
                                    <Download size={12} />
                                    <span>直接下载</span>
                                  </button>
                                ) : (
                                  <button
                                    type="button"
                                    className="wb-city-preset-btn"
                                    onClick={() => selectRun(run)}
                                  >
                                    <span>查看详情</span>
                                  </button>
                                )}
                              </div>
                            </div>
                          );
                        })}
                      </div>
                    </section>
                  );
                })()}

                {uncertainCreate && <p className="wb-notice mt-3">原请求资料：{createAttempt.current?.payload.datasets.map(datasetLabel).join('、')}。本次继续确认原请求，分类不改变其内容。</p>}
                {uncertainCreate && (
                  <div role="status" className="mt-3 rounded-lg bg-[var(--wbx-warn-soft)] border border-[var(--wbx-warn-border)] p-3 text-sm text-[var(--wbx-warn)] flex flex-wrap items-center justify-between gap-2">
                    <span>上次提交结果尚未确认，已锁定原选择。请点击“重新确认原请求”，或放弃原请求后重新选择。</span>
                    <button
                      type="button"
                      className={smallButton}
                      disabled={creating}
                      onClick={abandonUncertainCreate}
                    >
                      放弃原请求并解锁
                    </button>
                  </div>
                )}
                {!uncertainCreate && matchingRun && <div className="mt-3 rounded-lg bg-[var(--wbx-primary-soft)] border border-[var(--wbx-primary-border)] p-3 text-xs text-[var(--wbx-primary)] space-y-2"><p>{completedMatch ? '相同选择已有文件，可直接查看和下载。' : '相同选择已有任务正在执行，可直接查看进度。'}</p>{completedMatch && <label className="flex items-center gap-2"><input type="checkbox" checked={duplicateApproval === currentSelectionKey} disabled={creating} onChange={event => setDuplicateApproval(event.target.checked ? currentSelectionKey : '')} />重新采集，创建新版本</label>}</div>}
              </div>
              {/* @wbx:rail-start 执行规则与摘要（V2：右栏不再重复明细清单） */}
              <aside className="wbx-rail" aria-label="执行规则与摘要与开始任务">
                <div className="wbx-rail__card">
                  <header className="wbx-rail__head">
                    <div className="wbx-rail__title-wrap">
                      <h4 className="wbx-rail__title">执行规则与摘要</h4>
                      <span className="wbx-pill wbx-pill--neutral tabular-nums">
                        {datasets.length > 0
                          ? platform && activeDatasets.length === 0
                            ? `本页 0 项 · 跨平台待提交 ${datasets.length} 项`
                            : activePlatformCount > 1
                              ? `已选 ${datasets.length} 项 · 跨 ${activePlatformCount} 平台`
                              : activePlatformList[0] && platform && activePlatformList[0] !== platform
                                ? `已选 ${datasets.length} 项（${DOWNLOAD_PLATFORMS.find(item => item.id === activePlatformList[0])?.label || '其它平台'}）`
                                : `已选 ${datasets.length} 项`
                          : '0 项'}
                      </span>
                    </div>
                    {datasets.length > 0 && (
                      <button
                        type="button"
                        className="wbx-btn wbx-btn--ghost wbx-btn--sm"
                        disabled={formLocked}
                        onClick={() => {
                          setDatasets([]);
                          categorySelections.current[selectionScope] = [];
                        }}
                      >
                        清空
                      </button>
                    )}
                  </header>

                  {datasets.length > 0 && platform && activePlatformList.some(p => p !== platform) && (
                    <div className="wbx-rail__cross-note" role="note">
                      <span>
                        当前队列含{activePlatformList.filter(p => p !== platform).map(p => DOWNLOAD_PLATFORMS.find(item => item.id === p)?.label).filter(Boolean).join(' / ')}待提交项
                      </span>
                      <div className="wbx-rail__cross-actions">
                        {activePlatformList.find(p => p !== platform) && onSelectPlatform && (
                          <button
                            type="button"
                            className="wbx-rail__cross-btn"
                            onClick={() => {
                              const otherPlat = activePlatformList.find(p => p !== platform);
                              if (otherPlat) onSelectPlatform(otherPlat);
                            }}
                          >
                            切回查看 →
                          </button>
                        )}
                        <button
                          type="button"
                          className="wbx-rail__cross-btn is-muted"
                          disabled={formLocked}
                          onClick={() => setDatasets(prev => prev.filter(id => inferDatasetPlatform(id) === platform))}
                        >
                          仅清空其它平台
                        </button>
                      </div>
                    </div>
                  )}

                  <dl className="wbx-rail__facts">
                    {activePlatformCount > 1 && (
                      <div className="wbx-rail__fact">
                        <dt>合并提交</dt>
                        <dd className="wbx-rail__fact-strong">
                          {activePlatformList.map(p => DOWNLOAD_PLATFORMS.find(item => item.id === p)?.label).join(' + ')}（{crossPlatformPayloads.length} 批）
                        </dd>
                      </div>
                    )}
                    <div className="wbx-rail__fact">
                      <dt>处理城市</dt>
                      <dd title={cities.join('、')}>
                        {datasets.length === 0 ? (
                          <span className="wbx-rail__pending-hint">待选资料后配置</span>
                        ) : railSummary.cityLabel === '未选择城市' ? (
                          railHint ? (
                            <span className="wbx-rail__missing-text">待勾选城市</span>
                          ) : (
                            <button
                              type="button"
                              className="wbx-rail__missing-chip"
                              onClick={() => {
                                setPulsingStep('cities');
                                document.getElementById('step-01-cities')?.scrollIntoView({ behavior: 'smooth', block: 'center' });
                              }}
                            >
                              <span>未选择城市 · 去勾选 →</span>
                            </button>
                          )
                        ) : (
                          railSummary.cityLabel
                        )}
                      </dd>
                    </div>
                    <div className="wbx-rail__fact">
                      <dt>业务账期</dt>
                      <dd>
                        <span className="wbx-rail__mono">{railSummary.periodText}</span>
                        {railSummary.periodSpanBadge && <span className="wbx-pill wbx-pill--progress">{railSummary.periodSpanBadge}</span>}
                      </dd>
                    </div>
                    <div className="wbx-rail__fact">
                      <dt>{railSummary.thirdRowLabel}</dt>
                      <dd>{railSummary.thirdRowValue}</dd>
                    </div>
                    <div className="wbx-rail__fact">
                      <dt>预计任务量</dt>
                      <dd className="wbx-rail__fact-strong tabular-nums">
                        {estimateText}
                      </dd>
                    </div>
                  </dl>

                  <details className="wbx-rail__selected" open={datasets.length > 0 && datasets.length <= 6}>
                    <summary>查看已选资料（{datasets.length}）</summary>
                    {datasets.length > 0 ? (
                      <ul className="wbx-rail__list">
                        {datasets.map((id, index) => {
                          const cardMeta = getDatasetCardMeta(id, datasetLabel(id), globalConfig);
                          const itemPlat = inferDatasetPlatform(id);
                          return (
                            <li key={id} className="wbx-rail__item">
                              <span className="wbx-rail__item-index tabular-nums" aria-hidden="true">
                                {String(index + 1).padStart(2, '0')}
                              </span>
                              <span className={`wb-sys-badge is-${itemPlat === 'payout' ? 'baize' : itemPlat} wbx-rail__item-badge`}>
                                {systemShortLabel(itemPlat === 'payout' ? 'baize' : itemPlat)}
                              </span>
                              <span className="wbx-rail__item-name" title={datasetLabel(id)}>{cardMeta.title}</span>
                              <button
                                type="button"
                                className="wbx-rail__item-remove"
                                disabled={formLocked}
                                aria-label={`移除 ${datasetLabel(id)}`}
                                onClick={() => setDatasets(values => values.filter(v => v !== id))}
                              >
                                ×
                              </button>
                            </li>
                          );
                        })}
                      </ul>
                    ) : (
                      <p className="wbx-hint">尚未勾选采集资料，在「01 选择资料」勾选后这里会列出摘要。</p>
                    )}
                  </details>

                  <div className="wbx-rail__actions">
                    <button
                      type="button"
                      onClick={() => void startDownload()}
                      disabled={creating || (!uncertainCreate && !canSubmit)}
                      className="wbx-btn wbx-btn--primary wbx-btn--lg wbx-rail__submit"
                    >
                      {creating ? <Loader2 size={16} className="animate-spin" /> : <CloudDownload size={16} />}
                      <span>
                        {creating
                          ? '提交中…'
                          : uncertainCreate
                            ? '确认原请求'
                            : matchingRun && !TERMINAL_STATUSES.has(matchingRun.status)
                              ? '查看进行中任务'
                              : completedMatch && duplicateApproval !== currentSelectionKey
                                ? '查看已有文件'
                                : activePlatformCount > 1
                                  ? `一键合并提交 (${datasets.length} 项)`
                                  : rawSelectedDatasets.length === 0 && selectedGeneratorIds.length > 0
                                    ? '生成报表'
                                    : '开始下载'}
                      </span>
                    </button>
                    {onAutoJumpTaskCenterChange && (
                      <label
                        className="wbx-autojump-toggle"
                        title="开启后提交成功将自动定位到任务中心；取消勾选可留在当前页连续提交多批任务"
                      >
                        <input
                          type="checkbox"
                          checked={autoJumpTaskCenter}
                          disabled={creating || uncertainCreate}
                          onChange={e => onAutoJumpTaskCenterChange(e.target.checked)}
                        />
                        <span>提交后进入任务中心</span>
                      </label>
                    )}
                    {railHint && (
                      <p className={`wbx-hint ${railHint.tone === 'warn' ? 'wbx-hint--warn' : 'wbx-hint--guide'}`}>
                        {railHint.run ? (
                          <button
                            type="button"
                            className="wbx-hint__link"
                            title={railHint.title}
                            onClick={railHint.run}
                          >
                            {railHint.tone === 'warn' ? (
                              <AlertTriangle size={13} className="shrink-0" />
                            ) : (
                              <span className="inline-block w-1.5 h-1.5 rounded-full bg-[var(--wbx-primary-solid)] shrink-0" aria-hidden="true" />
                            )}
                            <span>{railHint.text}</span>
                          </button>
                        ) : (
                          <span>{railHint.text}</span>
                        )}
                      </p>
                    )}
                    {submittedTaskInfo && (
                      <div role="status" className="wbx-rail__done">
                        <div className="wbx-rail__done-head">
                          <span>
                            <CheckCircle2 size={14} className="shrink-0" />
                            已成功创建任务
                          </span>
                          <button
                            type="button"
                            className="wbx-rail__item-remove"
                            onClick={() => setSubmittedTaskInfo(null)}
                            aria-label="关闭提示"
                          >
                            <X size={13} />
                          </button>
                        </div>
                        <p className="wbx-rail__done-desc">任务已在后台执行，可直接查看进度与结果。</p>
                        <button
                          type="button"
                          className="wbx-btn wbx-btn--sm"
                          onClick={() => {
                            setHistoryFocusId(submittedTaskInfo.id);
                            selectedIdRef.current = submittedTaskInfo.id;
                            setSelectedId(submittedTaskInfo.id);
                            setView('history');
                          }}
                        >
                          查看本次任务
                        </button>
                      </div>
                    )}
                  </div>
                </div>
              </aside>
              {/* @wbx:rail-end */}
              {clearConfirm && (
                <WorkbenchDrawer title="清空已选资料" onClose={() => setClearConfirm(false)}>
                  <p>将清空右栏当前已选的 {datasets.length} 类资料勾选，本次配置的其它范围与账期不受影响。</p>
                  <p className="wbx-hint">仅清空当前勾选，不会删除已采集的数据，也不影响历史任务与已生成文件。</p>
                  <div className="wbx-dialog-actions">
                    <button type="button" className="wbx-btn" onClick={() => setClearConfirm(false)}>
                      取消
                    </button>
                    <button
                      type="button"
                      className="wbx-btn wbx-btn--danger"
                      onClick={() => {
                        setDatasets([]);
                        setClearConfirm(false);
                      }}
                    >
                      确认清空
                    </button>
                  </div>
                </WorkbenchDrawer>
              )}
            </>}
        </section>
      </>}
          </>
        );
      })()}

      {historyMounted && (() => {
        const stageMeta = getStageHeaderMeta(taskKind === 'generate' ? 'generate' : 'download', platform, 'history', globalConfig);
        const historyHidden = view !== 'history';
        const historyActive = isVisible && !historyHidden;
        return (
          <div
            hidden={historyHidden}
            aria-hidden={historyHidden || undefined}
            className={`wbx-route-stage${recordModule ? ` ${panel} wb-task-form wb-stage-history-card` : ''}`}
          >
            <KeepAliveHistoryStage active={historyActive}>
            {recordModule && (
              <div className="wb-form-heading wb-stage-history-heading">
                <div className="wb-stage-heading-left">
                  <div className="wb-stage-title-row">
                    <h2>{stageMeta.title}</h2>
                    <button type="button" className="wb-button text-xs" onClick={() => setView('create')}>
                      返回配置
                    </button>
                  </div>
                  <p className="wb-muted">{stageMeta.subtitle}</p>
                </div>
              </div>
            )}
            <div className={recordModule ? 'wb-stage-history-body' : undefined}>
              <DownloadRecords
                visible={isVisible && view === 'history'}
                initialRunId={historyFocusId}
                initialFocusRun={selectedRun}
                onInitialFocusHandled={() => setHistoryFocusId('')}
                highlightTaskId={highlightTaskId}
                onHighlightHandled={onHighlightHandled}
                returnTarget={returnTarget}
                onReturnSource={onReturnSource}
                key={recordModule || 'all'}
                recordModule={recordModule}
                apiFetch={apiFetch}
                workspaceId={workspaceId}
                selectedRunId={selectedId}
                reviewSummary={selectedRun?.review_summary}
                datasetLabel={datasetLabel}
                refreshVersion={navigation?.version}
                unified
                onNavigateGenerate={onNavigateGenerate}
                onNavigatePayroll={onNavigatePayroll}
                onOpenFengshenLogin={onOpenFengshenLogin ? () => onOpenFengshenLogin(user.id) : undefined}
                onRetryTask={record => {
                  const nextDatasets = Array.isArray(record.datasets) ? record.datasets : [];
                  if (inferTaskKind(nextDatasets) === 'generate') {
                    const genId = nextDatasets.find(isGenerator) || 'payment_binding';
                    onSelectReport?.(genId);
                    onTaskKindChange?.('generate');
                  } else {
                    if (nextDatasets.some(isBaize)) {
                      onSelectPlatform?.('payout');
                    } else if (nextDatasets.some(isXiaoxiang)) {
                      onSelectPlatform?.('xiaoxiang');
                    } else if (nextDatasets.some(isMdr)) {
                      onSelectPlatform?.('lanorange_mdr');
                    } else {
                      onSelectPlatform?.('fengshen');
                    }
                    onTaskKindChange?.('download');
                  }
                  const nextCities = (record.cities || []).filter(
                    city => city !== '全部城市' && (!options || options.cities.some(item => item.name === city && !item.disabled)),
                  );
                  if (nextCities.length) setCities(nextCities);
                  const validDatasets = nextDatasets.filter(
                    id => !options || options.datasets.some(item => item.id === id),
                  );
                  if (validDatasets.length) setDatasets(validDatasets);
                  if (record.start && record.end && DATE_PATTERN.test(record.start) && DATE_PATTERN.test(record.end)) {
                    setStart(record.start);
                    setEnd(record.end);
                  }
                  setDuplicateApproval('');
                  setRequestError('');
                  setView('create');
                }}
        onOpenAttempt={id => {
          setRequestError('');
          attemptOpenController.current?.abort();
          const controller = new AbortController(); attemptOpenController.current = controller;
          void getJson(`${API_ROOT}/runs/${encodeURIComponent(id)}`, { signal: AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]) })
            .then(data => {
              if (controller.signal.aborted || !data?.run) return;
              const nextRun: DownloadRun = data.run;
              setView('history');
              selectedIdRef.current = nextRun.id;
              setSelectedId(nextRun.id);
              setSelectedRun(nextRun);
              setRetryKeys([]);
              setRequestError('');
            })
            .catch(error => { if (!controller.signal.aborted) setRequestError(error.message); });
        }}
        execution={<>
{selectedRun && (() => {
  const totalItemsCount = selectedRun.items?.length || 0;
  const successItemsCount = selectedRun.items?.filter(i => i.status === 'success').length || 0;
  const keyLogs = filterHighValueLogs(
    (selectedRun.logs || []).map(entry => ({
      ...entry,
      text: entry.message,
    })),
  );
  const runElapsedSeconds = (() => {
    const startMs = selectedRun.created_at ? Date.parse(selectedRun.created_at) : NaN;
    const runMeta = selectedRun as { finished_at?: string; updated_at?: string; last_activity_at?: string };
    const rawEnd = runMeta.finished_at || runMeta.updated_at || runMeta.last_activity_at;
    const endMs = rawEnd
      ? Date.parse(rawEnd)
      : activeRun
        ? Date.now()
        : NaN;
    if (Number.isFinite(startMs) && Number.isFinite(endMs) && endMs >= startMs) {
      return (endMs - startMs) / 1000;
    }
    const itemSum = (selectedRun.items || []).reduce(
      (sum, it: any) => (typeof it.elapsed_seconds === 'number' && Number.isFinite(it.elapsed_seconds) ? sum + it.elapsed_seconds : sum),
      0,
    );
    return itemSum > 0 ? itemSum : null;
  })();
  const perfStages: Record<string, { seconds?: number }> = (selectedRun as any).performance?.stages || {};
  const sumStages = (keys: string[]): number | null => {
    let total = 0;
    let found = false;
    for (const k of keys) {
      const sec = perfStages[k]?.seconds;
      if (typeof sec === 'number' && Number.isFinite(sec) && sec >= 0) {
        total += sec;
        found = true;
      }
    }
    return found ? total : null;
  };
  const downloadStageSeconds = sumStages([
    'phase:preparing',
    'phase:submitting',
    'phase:waiting_export',
    'phase:downloading',
  ]);
  const execStageSeconds =
    sumStages(['phase:validating', 'phase:generating', 'phase:publishing']) ??
    sumStages(['orders:finalize_seconds']);
  const manifestOkCount = rawSources.length > 0 ? rawSources.length : successItemsCount;
  const manifestFailCount = failedItems.length;
  return <div className="min-w-0 space-y-3 text-xs">
    {/* 性能与下载结果概览栏（对齐兼职核算：总耗时 / 资料下载 / 文件执行 / 资料清单） */}
    <div className="pq-perf-strip">
      <div className="pq-perf-metric">
        <span className="pq-perf-metric-label">总耗时</span>
        <strong className="pq-perf-metric-val tabular-nums">{formatDurationCompact(runElapsedSeconds)}</strong>
      </div>
      <div className="pq-perf-metric">
        <span className="pq-perf-metric-label">资料下载</span>
        <strong className="pq-perf-metric-val tabular-nums">{formatDurationCompact(downloadStageSeconds)}</strong>
      </div>
      <div className="pq-perf-metric">
        <span className="pq-perf-metric-label">文件执行</span>
        <strong className="pq-perf-metric-val tabular-nums">{formatDurationCompact(execStageSeconds)}</strong>
      </div>
      <div className="pq-perf-metric">
        <span className="pq-perf-metric-label">资料清单</span>
        <strong className="pq-perf-metric-val tabular-nums">
          <span className="is-ok">{manifestOkCount} 成功</span>
          {manifestFailCount > 0 && (
            <span className="is-fail"> · {manifestFailCount} 失败</span>
          )}
        </strong>
      </div>
    </div>

    {(selectedRun.waybill_all_city_send || (activeRun && selectedRun.phase_since) || selectedRun.queue_position || totalItemsCount === 0) && (
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2 text-[var(--wbx-text-secondary)]">
          {selectedRun.waybill_all_city_send && (
            <span className="rounded px-1.5 py-0.5 text-[11px] font-medium bg-[var(--wbx-primary-soft)] text-[var(--wbx-primary)]">
              仅全城送
            </span>
          )}
          {activeRun && selectedRun.phase_since && <span className="text-[var(--wbx-text-muted)]"><LiveElapsedLabel since={selectedRun.phase_since} /></span>}
          {selectedRun.queue_position ? <span className="text-[var(--wbx-warn)]">排队第 {selectedRun.queue_position} 位</span> : null}
        </div>
        {totalItemsCount === 0 && (
          <div className="flex items-center gap-1.5">
            {activeRun ? (
              <button type="button" className={smallButton} disabled={cancelling || ['cancelling', 'canceling'].includes(selectedRun.status)} onClick={() => void cancelDownload()}>
                {cancelling ? <Loader2 size={12} className="animate-spin" /> : <Square size={12} />}停止
              </button>
            ) : (
              <button type="button" className={smallButton} disabled={selectedRun.items?.some(item => item.submission_state === 'unknown')} onClick={() => prefillFromRun(selectedRun)}>
                <RefreshCw size={12} />重新采集
              </button>
            )}
          </div>
        )}
      </div>
    )}

    {activeRun && (
      <div role="progressbar" aria-label="下载进度" aria-valuenow={Math.round(progress)} aria-valuemin={0} aria-valuemax={100} className="h-1.5 overflow-hidden rounded-full bg-[var(--wbx-surface-muted)]">
        <div style={{ width: `${progress}%` }} className="h-full bg-[var(--wbx-primary-solid)] transition-all" />
      </div>
    )}

    {summaryHint && (
      <p role="status" className={`rounded-md px-2.5 py-1.5 ${summaryDetail?.stage === 'failed' ? 'bg-[var(--wbx-danger-soft)] text-[var(--wbx-danger)]' : 'bg-[var(--wbx-primary-soft)] text-[var(--wbx-primary)]'}`}>
        {summaryHint}
      </p>
    )}
    {waitingLogin && (
      <div className="rounded-lg bg-[var(--wbx-warn-soft)] border border-[var(--wbx-warn-border)] p-2.5 text-[var(--wbx-warn)] flex items-center justify-between gap-2">
        <span>{selectedRun.datasets.some(id => isMdr(id) || isAbnormalRiders(id) || isBaize(id) || isXiaoxiang(id)) ? '此任务需要来源认证。' : '完成风神登录后，任务将继续。'}</span>
        {selectedRun.datasets.some(id => isMdr(id) || isAbnormalRiders(id) || isBaize(id) || isXiaoxiang(id)) ? (
          <button className={smallButton} onClick={() => window.dispatchEvent(new CustomEvent('workbench:connections', { detail: selectedRun.datasets.some(isBaize) ? 'baize' : selectedRun.datasets.some(isXiaoxiang) ? 'xiaoxiang' : 'lanorange_mdr' }))}>完成验证</button>
        ) : onOpenFengshenLogin ? (
          <button type="button" onClick={() => onOpenFengshenLogin(user.id)} className={smallButton}><KeyRound size={12} />打开风神登录</button>
        ) : null}
      </div>
    )}
    {selectedRun.phase === 'waiting_manual' && (
      <p role="status" className="rounded-lg bg-[var(--wbx-warn-soft)] border border-[var(--wbx-warn-border)] p-2.5 text-[var(--wbx-warn)]">平台要求额外验证，当前任务已暂停。</p>
    )}
    {selectedRun.error && (
      <p role="alert" className="rounded-lg bg-[var(--wbx-danger-soft)] border border-[var(--wbx-danger-border)] p-2.5 text-[var(--wbx-danger)] break-words">{selectedRun.error}</p>
    )}
    {canRecoverDetail(selectedRun) && (
      <div className="rounded-lg bg-[var(--wbx-primary-soft)] border border-[var(--wbx-primary-border)] p-2.5 text-[var(--wbx-primary)] flex items-center justify-between gap-2">
        <span>可继续查询已提交的明细任务。</span>
        <button type="button" className={smallButton} disabled={!!resumingRunId} onClick={() => void resumeDetail()}>
          {resumingRunId ? <Loader2 size={12} className="animate-spin" /> : <RefreshCw size={12} />}恢复下载
        </button>
      </div>
    )}

    {/* 异常/失败子项直接高亮展示 */}
    {failedItems.length > 0 && (
      <div className="space-y-2 rounded-lg border border-[var(--wbx-danger-border)] bg-[var(--wbx-danger-soft)] p-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="font-medium text-[var(--wbx-danger)]">异常待处理项（{failedItems.length}）</span>
          {!activeRun && selectedRecoverable.length > 0 && (
            <button
              type="button"
              className="wb-retry-all-failed-btn"
              disabled={retryPending || uncertainRetry}
              onClick={() => void retrySelected(selectedRecoverable)}
            >
              <RefreshCw size={11} className={retryPending ? 'animate-spin' : ''} />
              <span>一键重试全部失败城（{selectedRecoverable.length}）</span>
            </button>
          )}
        </div>
        <div className="space-y-1.5 max-h-56 overflow-y-auto">
          {failedItems.map((item, index) => (
            <div key={`${itemKey(item)}-fail-${index}`} className="rounded-md bg-[var(--wbx-surface)] border border-rose-100 px-2.5 py-2">
              <div className="flex items-center justify-between gap-2">
                <span className="font-medium text-[var(--wbx-text)]">{item.city} · {datasetLabel(item.dataset)}</span>
                <div className="flex items-center gap-1.5 shrink-0">
                  {!activeRun && recoverable(item) && (
                    <button
                      type="button"
                      className="wb-retry-single-btn"
                      disabled={retryPending || uncertainRetry}
                      onClick={() => void retrySelected(item)}
                    >
                      <RefreshCw size={10.5} className={retryPending ? 'animate-spin' : ''} />
                      <span>重试</span>
                    </button>
                  )}
                  <span className={`rounded px-1.5 py-0.5 ${statusInfo(item.status).color}`}>{statusInfo(item.status).label}</span>
                </div>
              </div>
              {item.error && <p className="mt-1 text-[var(--wbx-danger)] break-words">{item.error}</p>}
            </div>
          ))}
        </div>
      </div>
    )}

    {/* 资料下载与准备清单（支持超长列表默认折叠前 30 条防卡顿；成品下载统一收口在抽屉右下角） */}
    {(() => {
      const allRunFiles = (selectedRun.files || []).filter((f: any) => !f.record_hidden);
      const filesByScope = new Map<string, any[]>();
      for (const f of allRunFiles) {
        const key = `${f.city || ''}\u0001${f.dataset || ''}\u0001${f.start || ''}\u0001${f.end || ''}`;
        const list = filesByScope.get(key);
        if (list) list.push(f);
        else filesByScope.set(key, [f]);
      }
      const itemRows = (selectedRun.items || []).map((item: any, index: number) => {
        const key = `${item.city || ''}\u0001${item.dataset || ''}\u0001${item.start || ''}\u0001${item.end || ''}`;
        return { kind: 'item' as const, key: `${itemKey(item)}-${index}`, item, matchedFiles: filesByScope.get(key) || [] };
      });
      const showRawSources = rawSources.length > 0;
      const totalManifestRows = showRawSources ? rawSources.length : itemRows.length;
      const MANIFEST_LIMIT = 30;
      const visibleRawSources = showAllManifestRows ? rawSources : rawSources.slice(0, MANIFEST_LIMIT);
      const visibleItemRows = showAllManifestRows ? itemRows : itemRows.slice(0, MANIFEST_LIMIT);
      if (totalManifestRows === 0) return null;
      return (
        <div className="pq-manifest-box">
          <div className="pq-manifest-head">
            <span className="pq-manifest-title">资料下载与准备清单（{totalManifestRows} 项）</span>
            <div className="flex items-center gap-1.5">
              {totalManifestRows > MANIFEST_LIMIT && (
                <button
                  type="button"
                  className={smallButton}
                  onClick={() => setShowAllManifestRows(v => !v)}
                >
                  {showAllManifestRows ? `收起（仅显示前 ${MANIFEST_LIMIT} 项）` : `展开全部（${totalManifestRows} 项）`}
                </button>
              )}
              {activeRun ? (
                <button type="button" className={smallButton} disabled={cancelling || ['cancelling', 'canceling'].includes(selectedRun.status)} onClick={() => void cancelDownload()}>
                  {cancelling ? <Loader2 size={12} className="animate-spin" /> : <Square size={12} />}停止
                </button>
              ) : (
                <button type="button" className={smallButton} disabled={selectedRun.items?.some(item => item.submission_state === 'unknown')} onClick={() => prefillFromRun(selectedRun)}>
                  <RefreshCw size={12} />重新采集
                </button>
              )}
            </div>
          </div>
          <div className="pq-manifest-scroll">
            <table className="pq-manifest-table">
              <thead>
                <tr>
                  <th>资料项</th>
                  <th>状态</th>
                  <th>耗时</th>
                  <th>文件 / 说明</th>
                  <th className="pq-manifest-action-col">操作</th>
                </tr>
              </thead>
              <tbody>
                {showRawSources ? (
                  visibleRawSources.map(src => {
                    const dlToken = `raw:${src.id}`;
                    return (
                      <tr key={src.id}>
                        <td className="pq-manifest-name">{src.label}</td>
                        <td>
                          <span className="pq-manifest-pill is-ok">
                            <CheckCircle2 size={11.5} aria-hidden="true" />
                            <span>下载成功</span>
                          </span>
                        </td>
                        <td className="pq-manifest-dur tabular-nums">
                          {formatDurationCompact(src.elapsed_seconds)}
                        </td>
                        <td className="pq-manifest-detail">
                          <span className="pq-manifest-files" title={src.name}>{src.name}</span>
                        </td>
                        <td className="pq-manifest-action-col">
                          <button
                            type="button"
                            className="pq-manifest-dl-btn"
                            disabled={!!fileBusy}
                            title={`下载 ${src.name}`}
                            onClick={() => void downloadRawSource(src.id, src.name)}
                          >
                            {fileBusy === dlToken ? <Loader2 size={11.5} className="animate-spin" aria-hidden="true" /> : <Download size={11.5} aria-hidden="true" />}
                            <span>下载</span>
                          </button>
                        </td>
                      </tr>
                    );
                  })
                ) : (
                  visibleItemRows.map(({ key, item, matchedFiles }) => {
                    const isOk = item.status === 'success';
                    const isFail = item.status === 'error' || item.status === 'interrupted';
                    const isSkip = item.status === 'cancelled';
                    const statusTone = isOk ? 'ok' : isFail ? 'fail' : isSkip ? 'skip' : 'run';
                    const primaryFile = matchedFiles[0];
                    return (
                      <tr key={key}>
                        <td className="pq-manifest-name">{item.city} · {datasetLabel(item.dataset)}</td>
                        <td>
                          <span className={`pq-manifest-pill is-${statusTone}`}>
                            {isOk && <CheckCircle2 size={11.5} aria-hidden="true" />}
                            {isFail && <XCircle size={11.5} aria-hidden="true" />}
                            {!isOk && !isFail && !isSkip && <Loader2 size={11} className="animate-spin" aria-hidden="true" />}
                            <span>{isOk ? '下载成功' : statusInfo(item.status).label}</span>
                          </span>
                        </td>
                        <td className="pq-manifest-dur tabular-nums">
                          {formatDurationCompact(item.elapsed_seconds)}
                        </td>
                        <td className="pq-manifest-detail">
                          {isFail && item.error ? (
                            <span className="pq-manifest-err" title={item.error}>{item.error}</span>
                          ) : primaryFile ? (
                            <span className="pq-manifest-files" title={primaryFile.name}>{primaryFile.name}</span>
                          ) : (
                            <span className="pq-manifest-note">{phaseLabel(item.phase)}</span>
                          )}
                        </td>
                        <td className="pq-manifest-action-col">
                          {primaryFile?.id ? (
                            <button
                              type="button"
                              className="pq-manifest-dl-btn"
                              disabled={!!fileBusy}
                              title={`下载 ${primaryFile.name}`}
                              onClick={() => void downloadFile(primaryFile.id, primaryFile.name)}
                            >
                              {fileBusy === primaryFile.id ? <Loader2 size={11.5} className="animate-spin" aria-hidden="true" /> : <Download size={11.5} aria-hidden="true" />}
                              <span>下载</span>
                            </button>
                          ) : (
                            <span className="pq-manifest-note">—</span>
                          )}
                        </td>
                      </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          </div>
        </div>
      );
    })()}

    {/* 精简关键节点日志（默认展示最新 40 条防卡顿，支持展开全部） */}
    {keyLogs.length > 0 && (() => {
      const LOG_LIMIT = 40;
      const visibleLogs = showAllKeyLogs ? keyLogs : keyLogs.slice(-LOG_LIMIT);
      return (
        <div className="space-y-1.5">
          <div className="flex items-center justify-between gap-2">
            <div className="text-[11px] font-medium text-[var(--wbx-text-muted)]">
              关键节点日志（{keyLogs.length} 条{!showAllKeyLogs && keyLogs.length > LOG_LIMIT ? `，当前显示最新 ${LOG_LIMIT} 条` : ''}）
            </div>
            {keyLogs.length > LOG_LIMIT && (
              <button
                type="button"
                className="text-[11px] text-[var(--wbx-accent)] hover:underline"
                onClick={() => setShowAllKeyLogs(v => !v)}
              >
                {showAllKeyLogs ? `收起至最新 ${LOG_LIMIT} 条` : `展开全部 ${keyLogs.length} 条`}
              </button>
            )}
          </div>
          <ol className="pq-compact-log-list">
            {visibleLogs.map((log, index) => (
              <li key={`${log.time}-${index}`} className="pq-compact-log-item">
                <span className="pq-compact-log-dot" aria-hidden="true" />
                <time className="pq-compact-log-time tabular-nums">{displayTime(log.time).slice(-8)}</time>
                <span className="pq-compact-log-text">{log.message}</span>
              </li>
            ))}
          </ol>
        </div>
      );
    })()}
  </div>;
})()}
        </>}
              />
            </div>
            </KeepAliveHistoryStage>
          </div>
        );
      })()}

    {issueRulesOpen && (
      <IssueRuleEditor
        open
        apiFetch={apiFetch}
        cities={cities}
        onClose={() => setIssueRulesOpen(false)}
      />
    )}

    </div>
  );
}
