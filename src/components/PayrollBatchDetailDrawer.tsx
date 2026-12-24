import React, { useEffect, useState } from 'react';
import {
  AlertTriangle,
  ArrowRight,
  Check,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  Clock,
  Copy,
  Download,
  ExternalLink,
  FileCheck2,
  FileSpreadsheet,
  FolderOpen,
  Gauge,
  ListChecks,
  Loader2,
  Pencil,
  RefreshCw,
  RotateCw,
  Scissors,
  SlidersHorizontal,
  Square,
  Terminal,
  Trash2,
  X,
  XCircle,
} from 'lucide-react';
import { WorkbenchDrawer } from './WorkbenchDrawer';
import { PayrollReviewSummary } from './PayrollReviewSummary';
import { businessLogEntries } from '../lib/payrollBusinessLogs';
import { filterHighValueLogs, formatDurationCompact } from '../lib/logNoiseFilter';
import {
  canPermanentlyDeletePayrollTask,
  copyTextToClipboard,
  extractPayrollReviewAlert,
  formatPayrollDateTime,
  payrollCycleLabel,
  payrollElapsed,
  payrollMatchModeLabel,
  payrollModeName,
  payrollPeriodRange,
  payrollQueueRunning,
  payrollQueueStatus,
  payrollTypeTone,
  resolvePayrollApprovalCode,
  resolvePayrollGeneratedAt,
  type PayrollPostActionRun,
  type PayrollQueueTask,
} from '../lib/payrollQueue';
import { toneClass } from '../lib/statusSemantics';

export type PayrollDetailTab = 'activity' | 'review' | 'base-fee' | 'refresh-price' | 'exclude-problems';

function stripPathPrefix(raw: string): string {
  const text = String(raw || '').trim();
  if (!text) return '';
  const parts = text.split(/[\\/]+/).filter(Boolean);
  return parts.length ? parts[parts.length - 1] : text;
}

function formatBytesCompact(bytes?: number | null): string {
  if (bytes === null || bytes === undefined || !Number.isFinite(bytes) || bytes <= 0) return '—';
  if (bytes < 1024) return `${Math.round(bytes)} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

interface ParsedExcludeSummary {
  extracted: number;
  excluded: number;
  categories: Array<{ name: string; extracted: number; excluded: number }>;
  backupName?: string;
}

function parseExcludeRunSummary(message?: string | null): ParsedExcludeSummary | null {
  const text = String(message || '').trim();
  if (!text) return null;
  const totalMatch = text.match(/共提取\s*(\d+)\s*条[，,]\s*实际剔除\s*(\d+)\s*条/);
  if (!totalMatch) return null;
  const categories: Array<{ name: string; extracted: number; excluded: number }> = [];
  const catRe = /([^\s（(、，,：:]+)\s*提取\s*(\d+)\s*\/\s*剔除\s*(\d+)/g;
  let m: RegExpExecArray | null;
  while ((m = catRe.exec(text)) !== null) {
    categories.push({ name: m[1], extracted: Number(m[2]), excluded: Number(m[3]) });
  }
  const bakMatch = text.match(/上一版已备份为\s*([^）)\s]+)/);
  return {
    extracted: Number(totalMatch[1]),
    excluded: Number(totalMatch[2]),
    categories,
    backupName: bakMatch ? bakMatch[1] : undefined,
  };
}

export interface MaterialFileEntry {
  id: string;
  name: string;
  source: 'input' | 'origin' | string;
  source_label: string;
  size: number;
}

interface PayrollBatchDetailDrawerProps {
  task: PayrollQueueTask | null;
  tasks: PayrollQueueTask[];
  initialTab?: PayrollDetailTab;
  busy?: boolean;
  priceRefreshing?: boolean;
  problemExcluding?: boolean;
  localPriceError?: string;
  localExcludeError?: string;
  onClose: () => void;
  onSelectTask: (id: string) => void;
  onDownload: (task: PayrollQueueTask) => void;
  onFetchMaterialFiles?: (task: PayrollQueueTask, kind: string) => Promise<MaterialFileEntry[]>;
  onDownloadMaterial?: (task: PayrollQueueTask, kind: string, file?: MaterialFileEntry) => Promise<void>;
  onOpenMaterialsDirectory?: (task: PayrollQueueTask) => Promise<void> | void;
  onDownloadAllMaterials?: (task: PayrollQueueTask) => Promise<void>;
  onOpenDirectory: (task: PayrollQueueTask) => void;
  onStop: (task: PayrollQueueTask) => void;
  onRetry?: (task: PayrollQueueTask) => void;
  onConfirmDeductions?: (task: PayrollQueueTask) => void;
  onSaveApproval?: (task: PayrollQueueTask, code: string) => Promise<void>;
  onCopyApproval?: (code: string) => void;
  onOpenConnections: () => void;
  onOpenFengshenLogin: () => void;
  onOpenDeductions: () => void;
  onNavigateTaskCenter?: () => void;
  onPermanentDelete?: (task: PayrollQueueTask) => void;
}

function formatLogClock(value?: string) {
  if (!value) return '';
  const date = new Date(value);
  if (Number.isFinite(date.getTime())) {
    return new Intl.DateTimeFormat('zh-CN', {
      timeZone: 'Asia/Shanghai',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      hour12: false,
    }).format(date);
  }
  return value.match(/(?:T|\s)?(\d{2}:\d{2}(?::\d{2})?)/)?.[1] || value;
}

export function PayrollBatchDetailDrawer({
  task,
  tasks,
  initialTab,
  busy = false,
  priceRefreshing = false,
  problemExcluding = false,
  localPriceError,
  localExcludeError,
  onClose,
  onSelectTask,
  onDownload,
  onFetchMaterialFiles,
  onDownloadMaterial,
  onOpenMaterialsDirectory,
  onDownloadAllMaterials,
  onOpenDirectory,
  onStop,
  onRetry,
  onConfirmDeductions,
  onSaveApproval,
  onCopyApproval,
  onOpenConnections,
  onOpenFengshenLogin,
  onOpenDeductions,
  onNavigateTaskCenter,
  onPermanentDelete,
}: PayrollBatchDetailDrawerProps) {
  const [activeTab, setActiveTab] = useState<PayrollDetailTab>('activity');
  const [showAllActivity, setShowAllActivity] = useState(false);
  const [showTechnical, setShowTechnical] = useState(false);
  const [copiedTaskId, setCopiedTaskId] = useState(false);
  const [editingCode, setEditingCode] = useState(false);
  const [codeDraft, setCodeDraft] = useState('');
  const [savingCode, setSavingCode] = useState(false);
  const [copiedPriceRunId, setCopiedPriceRunId] = useState<string | null>(null);
  const [expandedMaterialKey, setExpandedMaterialKey] = useState<string | null>(null);
  const [materialFilesCache, setMaterialFilesCache] = useState<Record<string, MaterialFileEntry[]>>({});
  const [materialLoadingKey, setMaterialLoadingKey] = useState<string | null>(null);
  const [materialDownloadingId, setMaterialDownloadingId] = useState<string | null>(null);
  const [materialErrorMap, setMaterialErrorMap] = useState<Record<string, string>>({});

  useEffect(() => {
    setShowAllActivity(false);
    setShowTechnical(false);
    setCopiedTaskId(false);
    setCopiedPriceRunId(null);
    setEditingCode(false);
    setExpandedMaterialKey(null);
    setMaterialFilesCache({});
    setMaterialLoadingKey(null);
    setMaterialDownloadingId(null);
    setMaterialErrorMap({});
    if (!task) return;
    setCodeDraft(task.approval_code || '');
    if (initialTab) {
      setActiveTab(initialTab);
      return;
    }
    if (task.status === 'completed' && task.preparation?.result?.review_summary) {
      setActiveTab('review');
    } else {
      setActiveTab('activity');
    }
  }, [task?.id, task?.status, initialTab]);

  const currentIndex = task ? tasks.findIndex(item => item.id === task.id) : -1;
  const prevTask = currentIndex > 0 ? tasks[currentIndex - 1] : null;
  const nextTask = currentIndex >= 0 && currentIndex < tasks.length - 1 ? tasks[currentIndex + 1] : null;

  // 支持 ← / → 方向键快速切换上一条 / 下一条批次（编辑输入框时自动让位）
  useEffect(() => {
    if (!task) return;
    const onKeyDown = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null;
      if (target && ['INPUT', 'TEXTAREA', 'SELECT'].includes(target.tagName)) return;
      if (event.key === 'ArrowLeft' && prevTask) {
        event.preventDefault();
        onSelectTask(prevTask.id);
      } else if (event.key === 'ArrowRight' && nextTask) {
        event.preventDefault();
        onSelectTask(nextTask.id);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [task?.id, prevTask, nextTask, onSelectTask]);

  const [downloadingAllMaterials, setDownloadingAllMaterials] = useState(false);

  const handleDownloadAllMaterials = async () => {
    if (!task || !onDownloadAllMaterials || downloadingAllMaterials) return;
    setDownloadingAllMaterials(true);
    try {
      await onDownloadAllMaterials(task);
    } finally {
      setDownloadingAllMaterials(false);
    }
  };

  if (!task) return null;

  const state = payrollQueueStatus(task.status);
  const running = payrollQueueRunning(task);
  const isPaused = task.status === 'waiting_confirmation' || task.status === 'waiting_materials';
  const done = task.status === 'completed';
  const retryable = ['error', 'cancelled', 'interrupted'].includes(task.status) && !!onRetry;
  const generatedAt = resolvePayrollGeneratedAt(task);
  const canDelete = canPermanentlyDeletePayrollTask(task);
  const reviewAlert = extractPayrollReviewAlert(task);
  const periodRange = payrollPeriodRange(task.plan);
  const cycleLabel = payrollCycleLabel(task.plan);
  const typeTone = payrollTypeTone(task.mode);
  const rawLogs = task.logs?.length ? task.logs : task.preparation?.execution_logs || [];
  const { business: rawBusiness, technical } = businessLogEntries(rawLogs);
  const business = filterHighValueLogs(rawBusiness);
  const reviewSummary = task.preparation?.result?.review_summary;
  const perf = task.preparation?.performance as (Record<string, any> | undefined);
  const downloadRows = Array.isArray(task.preparation?.downloads) ? task.preparation!.downloads! : [];
  const fallbackItems = !downloadRows.length && task.preparation?.items
    ? Object.entries(task.preparation.items).map(([key, item]) => ({
        key,
        label: item.label || key,
        status: item.status || 'pending',
        detail: item.error || (item.status === 'ready' ? '已就绪' : item.status === 'omitted' ? '未参与本次核算' : '待准备'),
        elapsed_seconds: null as number | null,
        completed_groups: item.status === 'ready' ? 1 : 0,
        total_groups: 1,
        groups: [{ scope: 'all', label: '', status: item.status, detail: '', error: item.error || '', elapsed_seconds: null as number | null, files: [] as string[] }],
      }))
    : [];
  const materialManifest = downloadRows.length ? downloadRows : fallbackItems;
  const manifestSummary = materialManifest.reduce(
    (acc, row) => {
      if (row.status === 'ready' || row.status === 'success' || row.status === 'validating') acc.success += 1;
      else if (row.status === 'failed' || row.status === 'error') acc.failed += 1;
      else if (row.status === 'omitted' || row.status === 'cancelled') acc.skipped += 1;
      else acc.active += 1;
      return acc;
    },
    { success: 0, failed: 0, skipped: 0, active: 0 },
  );
  const isTaskInFlight =
    task.status === 'queued' || task.status === 'preparing' || task.status === 'calculating';
  const isDownloadInFlight = task.status === 'preparing' || manifestSummary.active > 0;
  const downloadSecondsFromRows = materialManifest.reduce(
    (sum, row) => (typeof row.elapsed_seconds === 'number' && Number.isFinite(row.elapsed_seconds) ? sum + row.elapsed_seconds : sum),
    0,
  );
  const downloadSeconds: number | null =
    typeof perf?.download_seconds === 'number' && Number.isFinite(perf.download_seconds)
      ? perf.download_seconds
      : !isDownloadInFlight && downloadSecondsFromRows > 0
        ? downloadSecondsFromRows
        : null;
  const calcSeconds: number | null =
    typeof perf?.elapsed_seconds === 'number' && Number.isFinite(perf.elapsed_seconds)
      ? perf.elapsed_seconds
      : null;
  const totalElapsedSeconds: number | null =
    typeof task.elapsed_seconds === 'number' && task.elapsed_seconds > 0
      ? task.elapsed_seconds
      : !isTaskInFlight && (downloadSeconds != null || calcSeconds != null)
        ? (downloadSeconds || 0) + (calcSeconds || 0)
        : null;
  const priceAction = task.post_actions?.refresh_price;
  const excludeAction = task.post_actions?.exclude_problems;
  const priceRuns: PayrollPostActionRun[] = Array.isArray(priceAction?.runs) ? priceAction.runs : [];
  const excludeRuns: PayrollPostActionRun[] = Array.isArray(excludeAction?.runs) ? excludeAction.runs : [];
  const priceRunCount = priceAction?.run_count ?? priceRuns.length;
  const excludeRunCount = excludeAction?.run_count ?? excludeRuns.length;
  const isPriceBusy = priceRefreshing || priceAction?.status === 'running';
  const isExcludeBusy = problemExcluding || excludeAction?.status === 'running';
  const shortTaskId = task.id ? task.id.slice(0, 6).toUpperCase() : '';
  const trimmedCode = resolvePayrollApprovalCode(task);
  const displayCode = trimmedCode || '—';
  const pct = Number.isFinite(task.progress) ? Math.max(0, Math.min(100, Math.round(task.progress))) : 0;

  const commitCode = async () => {
    if (!onSaveApproval) {
      setEditingCode(false);
      return;
    }
    const next = codeDraft.trim();
    if (next === trimmedCode) {
      setEditingCode(false);
      return;
    }
    setSavingCode(true);
    try {
      await onSaveApproval(task, next);
      setEditingCode(false);
    } catch {
      // 保留编辑态以便用户修正
    } finally {
      setSavingCode(false);
    }
  };

  const formatFileSize = (bytes: number): string => {
    if (!Number.isFinite(bytes) || bytes <= 0) return '';
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  };

  const handleMaterialActionClick = async (kind: string) => {
    if (!task?.batch_id || !onDownloadMaterial) return;
    if (expandedMaterialKey === kind) {
      setExpandedMaterialKey(null);
      return;
    }
    setMaterialErrorMap(prev => {
      if (!prev[kind]) return prev;
      const next = { ...prev };
      delete next[kind];
      return next;
    });
    try {
      let entries = materialFilesCache[kind];
      if (!entries && onFetchMaterialFiles) {
        setMaterialLoadingKey(kind);
        entries = await onFetchMaterialFiles(task, kind);
        setMaterialFilesCache(prev => ({ ...prev, [kind]: entries }));
        setMaterialLoadingKey(null);
      }
      if (!entries || entries.length === 0) {
        setMaterialErrorMap(prev => ({ ...prev, [kind]: '该资料项暂无可下载的源文件' }));
        return;
      }
      if (entries.length === 1) {
        setMaterialDownloadingId(`${kind}:${entries[0].id}`);
        await onDownloadMaterial(task, kind, entries[0]);
        return;
      }
      setExpandedMaterialKey(kind);
    } catch (err) {
      setMaterialErrorMap(prev => ({
        ...prev,
        [kind]: err instanceof Error ? err.message : '获取资料文件失败',
      }));
    } finally {
      setMaterialLoadingKey(curr => (curr === kind ? null : curr));
      setMaterialDownloadingId(null);
    }
  };

  const handleMaterialSingleDownload = async (kind: string, file?: MaterialFileEntry) => {
    if (!task?.batch_id || !onDownloadMaterial) return;
    const token = file ? `${kind}:${file.id}` : `${kind}:__all__`;
    setMaterialDownloadingId(token);
    setMaterialErrorMap(prev => {
      if (!prev[kind]) return prev;
      const next = { ...prev };
      delete next[kind];
      return next;
    });
    try {
      await onDownloadMaterial(task, kind, file);
    } catch (err) {
      setMaterialErrorMap(prev => ({
        ...prev,
        [kind]: err instanceof Error ? err.message : '下载资料失败',
      }));
    } finally {
      setMaterialDownloadingId(curr => (curr === token ? null : curr));
    }
  };

  return (
    <WorkbenchDrawer
      title={trimmedCode ? `批次详情 · ${trimmedCode}` : `批次详情 · ${task.plan?.city || shortTaskId || '核算批次'}`}
      wide
      bodyClassName="pq-drawer-body"
      onClose={onClose}
    >
      <div className="pq-drawer">
        {/* 1. 顶部快捷操作与上下批次切换条（支持 ←/→ 快捷键） */}
        <div className="pq-drawer__toolbar">
          <div className="pq-drawer__status-row">
            <span className={`wbx-pill ${toneClass(state.tone)}`}>
              {running && task.status !== 'stopping' && task.status !== 'queued' ? (
                <Loader2 size={12} className="animate-spin" />
              ) : (
                <span className="wbx-pill__dot" aria-hidden="true" />
              )}
              {state.label}
            </span>
            {reviewAlert && (
              <span className="pq-review-alert-chip tabular-nums">{reviewAlert.label}</span>
            )}
            {!!task.elapsed_seconds && (
              <span className="pq-drawer__meta-text tabular-nums">用时 {payrollElapsed(task.elapsed_seconds)}</span>
            )}
          </div>

          <div className="pq-drawer__nav-actions">
            {done && task.batch_id && (
              <button
                type="button"
                className="wbx-btn wbx-btn--sm"
                disabled={busy}
                onClick={() => onOpenDirectory(task)}
              >
                <FolderOpen size={13} aria-hidden="true" />
                <span>结果目录</span>
              </button>
            )}
            {onNavigateTaskCenter && (
              <button
                type="button"
                className="wbx-btn wbx-btn--sm wbx-btn--ghost"
                onClick={() => {
                  onClose();
                  onNavigateTaskCenter();
                }}
              >
                <ExternalLink size={12.5} aria-hidden="true" />
                <span>任务中心</span>
              </button>
            )}
            {retryable && (
              <button
                type="button"
                className="wbx-btn wbx-btn--primary wbx-btn--sm"
                disabled={busy}
                onClick={() => onRetry?.(task)}
              >
                <RotateCw size={12.5} aria-hidden="true" />
                <span>重新核算</span>
              </button>
            )}
            {running && (
              <button
                type="button"
                className="wbx-btn wbx-btn--danger wbx-btn--sm"
                disabled={busy || task.status === 'stopping'}
                onClick={() => onStop(task)}
              >
                <Square size={11.5} aria-hidden="true" />
                <span>
                  {task.status === 'stopping' ? '停止中' : task.status === 'queued' ? '取消排队' : '停止任务'}
                </span>
              </button>
            )}
            {tasks.length > 1 && currentIndex >= 0 && (
              <div className="pq-drawer__pager" aria-label="切换相邻批次" title="支持键盘 ← / → 切换">
                <button
                  type="button"
                  className="wbx-btn wbx-btn--sm wbx-btn--ghost"
                  disabled={!prevTask}
                  aria-label="上一条批次"
                  onClick={() => prevTask && onSelectTask(prevTask.id)}
                >
                  <ChevronLeft size={14} aria-hidden="true" />
                  <span>上一条</span>
                </button>
                <span className="pq-drawer__pager-pos tabular-nums">
                  {currentIndex + 1} / {tasks.length}
                </span>
                <button
                  type="button"
                  className="wbx-btn wbx-btn--sm wbx-btn--ghost"
                  disabled={!nextTask}
                  aria-label="下一条批次"
                  onClick={() => nextTask && onSelectTask(nextTask.id)}
                >
                  <span>下一条</span>
                  <ChevronRight size={14} aria-hidden="true" />
                </button>
              </div>
            )}
          </div>
        </div>

        {/* 2. 实时进度条（执行中蓝色 / 暂停等待琥珀色，0% 无伪进度占位） */}
        {(running || isPaused) && (
          <div className={`pq-drawer__livebar${isPaused ? ' is-paused' : ''}`}>
            <div className="pq-drawer__livebar-head">
              <span className="tabular-nums">
                {task.status === 'queued'
                  ? '排队等待采集/核算通道释放…'
                  : isPaused
                    ? `核算已暂停（当前进度 ${pct}%）`
                    : `核算进度：${pct}%`}
              </span>
              {task.current_action && (
                <span className="pq-drawer__livebar-note" title={task.current_action}>
                  {task.current_action}
                </span>
              )}
            </div>
            <div className="pq-drawer__track" aria-hidden="true">
              <span style={{ width: `${pct}%` }} />
            </div>
          </div>
        )}

        {/* 3. 状态指引条（待确认扣款支持就地一键确认继续；失败支持查看关联采集任务） */}
        {task.status === 'waiting_materials' && (task.preparation?.pause_reason || task.current_action) && (
          <div className="pq-drawer__callout is-warn" role="status">
            <div className="pq-drawer__callout-copy">
              <AlertTriangle size={14} aria-hidden="true" />
              <span>{task.preparation?.pause_reason || task.current_action}</span>
            </div>
            <div className="pq-drawer__callout-actions">
              <button type="button" className="wbx-btn wbx-btn--sm wbx-btn--primary" onClick={onOpenConnections}>
                检查平台授权
              </button>
              {onNavigateTaskCenter && (
                <button
                  type="button"
                  className="wbx-btn wbx-btn--sm"
                  onClick={() => {
                    onClose();
                    onNavigateTaskCenter();
                  }}
                >
                  <ExternalLink size={12.5} aria-hidden="true" />
                  <span>任务中心</span>
                </button>
              )}
            </div>
          </div>
        )}
        {task.preparation?.execution?.waiting_login && (
          <div className="pq-drawer__callout is-warn" role="status">
            <div className="pq-drawer__callout-copy">
              <AlertTriangle size={14} aria-hidden="true" />
              <span>
                {task.preparation.execution.waiting_verification
                  ? '正在等待骑手信息导出验证，完成后自动继续。'
                  : '正在等待平台登录授权，完成后自动继续。'}
              </span>
            </div>
            <button
              type="button"
              className="wbx-btn wbx-btn--sm wbx-btn--primary"
              onClick={task.mode === 'fengshen' ? onOpenFengshenLogin : onOpenConnections}
            >
              {task.preparation.execution.waiting_verification ? '打开验证码窗口' : '完成平台登录'}
            </button>
          </div>
        )}
        {task.status === 'waiting_confirmation' && (
          <div className="pq-drawer__callout is-warn" role="status">
            <div className="pq-drawer__callout-copy">
              <AlertTriangle size={14} aria-hidden="true" />
              <span>{task.current_action || '当前批次存在待确认的站点扣款配置。'}</span>
            </div>
            <div className="pq-drawer__callout-actions">
              {onConfirmDeductions && (
                <button
                  type="button"
                  className="wbx-btn wbx-btn--sm wbx-btn--primary"
                  disabled={busy}
                  onClick={() => onConfirmDeductions(task)}
                >
                  <Check size={13} aria-hidden="true" />
                  <span>确认口径并继续</span>
                </button>
              )}
              <button
                type="button"
                className="wbx-btn wbx-btn--sm"
                onClick={() => {
                  onClose();
                  onOpenDeductions();
                }}
              >
                <SlidersHorizontal size={13} aria-hidden="true" />
                <span>扣款配置</span>
              </button>
            </div>
          </div>
        )}
        {task.status === 'error' && (
          <div className="pq-drawer__callout is-danger" role="alert">
            <div className="pq-drawer__callout-copy">
              <AlertTriangle size={14} aria-hidden="true" />
              <span>{task.current_action || '核算异常终止，请查看下方执行动态定位具体原因。'}</span>
            </div>
            <div className="pq-drawer__callout-actions">
              {onNavigateTaskCenter && (
                <button
                  type="button"
                  className="wbx-btn wbx-btn--sm"
                  onClick={() => {
                    onClose();
                    onNavigateTaskCenter();
                  }}
                >
                  <ExternalLink size={12.5} aria-hidden="true" />
                  <span>查采集任务</span>
                </button>
              )}
            </div>
          </div>
        )}

        {/* 4. 精致 3×2 满排业务摘要网格（统一字号字重，审批编号已展示在标题中） */}
        <dl className="pq-drawer__facts pq-drawer__facts--six">
          <div>
            <dt>城市</dt>
            <dd>{task.plan?.city || '待识别'}</dd>
          </div>
          <div>
            <dt>结算周期</dt>
            <dd className="tabular-nums">{periodRange || '—'}</dd>
          </div>
          <div>
            <dt>核算类型</dt>
            <dd>
              <span>{payrollModeName(task)}</span>
              <span
                className={`pq-fact-chip${
                  task.match_mode === 'id_only'
                    ? ' is-id-only'
                    : task.match_mode === 'cross_station'
                      ? ' is-cross-station'
                      : ''
                }`}
              >
                {payrollMatchModeLabel(task.match_mode)}
              </span>
            </dd>
          </div>
          <div>
            <dt>申请人数</dt>
            <dd className="tabular-nums">{task.plan?.applicants != null ? `${task.plan.applicants} 人` : '—'}</dd>
          </div>
          <div>
            <dt>生成时间</dt>
            <dd className="tabular-nums">
              {generatedAt ? formatPayrollDateTime(generatedAt) : <span className="pq-empty-val">—</span>}
            </dd>
          </div>
          <div>
            <dt>任务编号</dt>
            <dd className="tabular-nums">
              <span className="font-mono" title={shortTaskId || ''}>
                {shortTaskId || '—'}
              </span>
              {shortTaskId && (
                <button
                  type="button"
                  className="pq-mini-copy-btn"
                  title={`复制任务编号：${shortTaskId}`}
                  onClick={() => {
                    void copyTextToClipboard(shortTaskId).then(ok => {
                      if (ok) {
                        setCopiedTaskId(true);
                        window.setTimeout(() => setCopiedTaskId(false), 1600);
                      }
                    });
                  }}
                >
                  {copiedTaskId ? <Check size={11.5} className="text-[var(--wbx-success)]" /> : <Copy size={11.5} />}
                </button>
              )}
            </dd>
          </div>
        </dl>

        {/* 5. 平铺分段切换页签 */}
        <div className="pq-drawer__tabs" role="tablist" aria-label="批次详情分段">
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === 'activity'}
            className={`pq-drawer__tab${activeTab === 'activity' ? ' is-active' : ''}`}
            onClick={() => setActiveTab('activity')}
          >
            <Terminal size={13.5} aria-hidden="true" />
            <span>执行动态</span>
            <span className="pq-drawer__tab-count tabular-nums">{business.length}</span>
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === 'review'}
            className={`pq-drawer__tab${activeTab === 'review' ? ' is-active' : ''}`}
            onClick={() => setActiveTab('review')}
          >
            <ListChecks size={13.5} aria-hidden="true" />
            <span>复核摘要</span>
            {done && !reviewAlert && <CheckCircle2 size={12.5} className="pq-drawer__tab-done" aria-hidden="true" />}
            {reviewAlert && <span className="pq-drawer__tab-warn tabular-nums">{reviewAlert.count}</span>}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === 'base-fee'}
            className={`pq-drawer__tab${activeTab === 'base-fee' ? ' is-active' : ''}`}
            onClick={() => setActiveTab('base-fee')}
          >
            <FileSpreadsheet size={13.5} aria-hidden="true" />
            <span>基础配送费</span>
            {Array.isArray((task.preparation?.result as any)?.base_delivery_fee_matrix?.rows) &&
              (task.preparation?.result as any).base_delivery_fee_matrix.rows.length > 0 && (
                <span className="pq-drawer__tab-count tabular-nums">
                  {(task.preparation?.result as any).base_delivery_fee_matrix.rows.length}
                </span>
              )}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === 'refresh-price'}
            className={`pq-drawer__tab${activeTab === 'refresh-price' ? ' is-active' : ''}`}
            onClick={() => setActiveTab('refresh-price')}
          >
            <RefreshCw size={13} className={isPriceBusy ? 'animate-spin' : ''} aria-hidden="true" />
            <span>数据重刷</span>
            {priceRunCount > 0 && <span className="pq-drawer__tab-count tabular-nums">{priceRunCount}</span>}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === 'exclude-problems'}
            className={`pq-drawer__tab${activeTab === 'exclude-problems' ? ' is-active' : ''}`}
            onClick={() => setActiveTab('exclude-problems')}
          >
            <Scissors size={13} aria-hidden="true" />
            <span>问题单剔除</span>
            {excludeRunCount > 0 && <span className="pq-drawer__tab-count tabular-nums">{excludeRunCount}</span>}
          </button>
        </div>

        {/* 6. 分段内容面板 */}
        <div className="pq-drawer__panel" role="tabpanel">
          {activeTab === 'activity' && (
            <div className="pq-drawer__section">
              {/* 1. 阶段性能总览 */}
              <div className="pq-perf-strip">
                <div className="pq-perf-metric">
                  <span className="pq-perf-metric-label">
                    <Clock size={12} aria-hidden="true" />
                    {isTaskInFlight ? '已用时' : '总耗时'}
                  </span>
                  <strong className="pq-perf-metric-val tabular-nums">
                    {formatDurationCompact(totalElapsedSeconds)}
                  </strong>
                </div>
                <div className="pq-perf-metric">
                  <span className="pq-perf-metric-label">
                    <Download size={12} aria-hidden="true" />
                    资料下载
                  </span>
                  <strong className="pq-perf-metric-val tabular-nums">
                    {downloadSeconds != null
                      ? formatDurationCompact(downloadSeconds)
                      : isDownloadInFlight
                        ? '进行中'
                        : '—'}
                  </strong>
                </div>
                <div className="pq-perf-metric">
                  <span className="pq-perf-metric-label">
                    <Gauge size={12} aria-hidden="true" />
                    核算生成
                  </span>
                  <strong className="pq-perf-metric-val tabular-nums">
                    {calcSeconds != null
                      ? formatDurationCompact(calcSeconds)
                      : task.status === 'calculating'
                        ? '进行中'
                        : '—'}
                  </strong>
                </div>
                <div className="pq-perf-metric">
                  <span className="pq-perf-metric-label">
                    <FileCheck2 size={12} aria-hidden="true" />
                    资料清单
                  </span>
                  <strong className="pq-perf-metric-val tabular-nums">
                    {materialManifest.length > 0 ? (
                      <>
                        <span className="is-ok">{manifestSummary.success} 成功</span>
                        {manifestSummary.failed > 0 && (
                          <span className="is-fail"> · {manifestSummary.failed} 失败</span>
                        )}
                        {manifestSummary.skipped > 0 && (
                          <span className="is-muted"> · {manifestSummary.skipped} 跳过</span>
                        )}
                      </>
                    ) : (
                      '—'
                    )}
                  </strong>
                </div>
              </div>

              {/* 2. 资料下载清单表 */}
              {materialManifest.length > 0 && (
                <div className="pq-manifest-box">
                  <div
                    className="pq-manifest-head"
                    style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}
                  >
                    <span className="pq-manifest-title">资料下载与准备清单（{materialManifest.length} 项）</span>
                    {task.batch_id && (onOpenMaterialsDirectory || onDownloadAllMaterials) && (
                      <div style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                        {onOpenMaterialsDirectory && (
                          <button
                            type="button"
                            className="wbx-btn wbx-btn--sm"
                            disabled={busy}
                            onClick={() => void onOpenMaterialsDirectory(task)}
                          >
                            <FolderOpen size={12.5} aria-hidden="true" />
                            <span>打开目录</span>
                          </button>
                        )}
                        {onDownloadAllMaterials && (
                          <button
                            type="button"
                            className="wbx-btn wbx-btn--sm"
                            disabled={busy || downloadingAllMaterials || manifestSummary.success === 0}
                            onClick={() => void handleDownloadAllMaterials()}
                          >
                            <Download size={12.5} aria-hidden="true" />
                            <span>{downloadingAllMaterials ? '打包中…' : '打包下载'}</span>
                          </button>
                        )}
                      </div>
                    )}
                  </div>
                  <div className="pq-manifest-scroll">
                    <table className="pq-manifest-table">
                      <thead>
                        <tr>
                          <th>资料项</th>
                          <th>状态</th>
                          <th>耗时</th>
                          <th>源文件</th>
                          <th>文件大小</th>
                          {task.batch_id && onDownloadMaterial && (
                            <th className="pq-manifest-action-col">操作</th>
                          )}
                        </tr>
                      </thead>
                      <tbody>
                        {materialManifest.map(row => {
                          const prepItem = task.preparation?.items?.[row.key] as any;
                          const inputNames: string[] = [];
                          if (Array.isArray(prepItem?.files)) {
                            for (const f of prepItem.files) {
                              const n = typeof f === 'string' ? f : f?.file;
                              if (n) inputNames.push(stripPathPrefix(String(n)));
                            }
                          }
                          if (prepItem?.file) inputNames.push(stripPathPrefix(String(prepItem.file)));
                          const uniqueInputNames = Array.from(new Set(inputNames.filter(Boolean)));
                          const groupNames = Array.from(
                            new Set(
                              (row.groups || [])
                                .flatMap(g => g.files || [])
                                .map(f => stripPathPrefix(String(f)))
                                .filter(Boolean),
                            ),
                          );
                          const files = uniqueInputNames.length > 0 ? uniqueInputNames : groupNames;
                          const errText =
                            (row.groups || []).find(g => g.error)?.error ||
                            (row.status === 'failed' || row.status === 'error' ? row.detail : '');
                          const isOk = row.status === 'ready' || row.status === 'success' || row.status === 'validating';
                          const isFail = row.status === 'failed' || row.status === 'error';
                          const isSkip = row.status === 'omitted' || row.status === 'cancelled';
                          const statusTone = isOk ? 'ok' : isFail ? 'fail' : isSkip ? 'skip' : 'run';
                          const statusLabel = row.status === 'ready' || row.status === 'success'
                            ? '下载成功'
                            : row.status === 'validating'
                              ? '已下载'
                              : isFail
                                ? '下载失败'
                                : row.status === 'omitted'
                                  ? '已跳过'
                                  : row.status === 'cancelled'
                                    ? '已停止'
                                    : row.status === 'waiting_login'
                                      ? '待登录'
                                      : row.status === 'running'
                                        ? '处理中'
                                        : '待下载';
                          const canDownloadRow =
                            Boolean(task.batch_id && onDownloadMaterial) &&
                            (isOk || files.length > 0);
                          const isExpanded = expandedMaterialKey === row.key;
                          const cachedFiles = materialFilesCache[row.key] || [];
                          const rowBytes: number | null =
                            typeof (row as any).file_bytes === 'number' && (row as any).file_bytes > 0
                              ? (row as any).file_bytes
                              : typeof prepItem?.bytes === 'number' && prepItem.bytes > 0
                                ? prepItem.bytes
                                : cachedFiles.length > 0
                                  ? cachedFiles.reduce((sum, f) => sum + (f.size || 0), 0)
                                  : null;
                          const isRowLoading = materialLoadingKey === row.key;
                          const isRowDownloading =
                            materialDownloadingId !== null &&
                            materialDownloadingId.startsWith(`${row.key}:`);
                          const rowDownloadErr = materialErrorMap[row.key];
                          const colSpan = task.batch_id && onDownloadMaterial ? 6 : 5;
                          return (
                            <React.Fragment key={row.key}>
                              <tr>
                                <td className="pq-manifest-name">{row.label}</td>
                                <td>
                                  <span className={`pq-manifest-pill is-${statusTone}`}>
                                    {isOk && <CheckCircle2 size={11.5} aria-hidden="true" />}
                                    {isFail && <XCircle size={11.5} aria-hidden="true" />}
                                    {!isOk && !isFail && !isSkip && <Loader2 size={11} className="animate-spin" aria-hidden="true" />}
                                    <span>{statusLabel}</span>
                                  </span>
                                </td>
                                <td className="pq-manifest-dur tabular-nums">
                                  {formatDurationCompact(row.elapsed_seconds)}
                                </td>
                                <td className="pq-manifest-detail">
                                  {isFail && errText ? (
                                    <span className="pq-manifest-err" title={errText}>{errText}</span>
                                  ) : files.length > 0 ? (
                                    <span className="pq-manifest-files" title={files.join('、')}>
                                      {files.length === 1 ? files[0] : `${files.length} 个文件（${files[0]} 等）`}
                                    </span>
                                  ) : (
                                    <span className="pq-manifest-note">{row.detail || '—'}</span>
                                  )}
                                  {rowDownloadErr && (
                                    <span className="pq-manifest-err">{rowDownloadErr}</span>
                                  )}
                                </td>
                                <td className="pq-manifest-dur tabular-nums">
                                  {formatBytesCompact(rowBytes)}
                                </td>
                                {task.batch_id && onDownloadMaterial && (
                                  <td className="pq-manifest-action-col">
                                    {canDownloadRow ? (
                                      <button
                                        type="button"
                                        className={`pq-manifest-dl-btn${isExpanded ? ' is-open' : ''}`}
                                        disabled={isRowLoading || isRowDownloading}
                                        onClick={() => void handleMaterialActionClick(row.key)}
                                        title={isExpanded ? '收起文件列表' : `下载「${row.label}」源数据`}
                                      >
                                        {isRowLoading || isRowDownloading ? (
                                          <Loader2 size={11.5} className="animate-spin" aria-hidden="true" />
                                        ) : (
                                          <Download size={11.5} aria-hidden="true" />
                                        )}
                                        <span>{isExpanded ? '收起' : '下载'}</span>
                                      </button>
                                    ) : (
                                      <span className="pq-manifest-note">—</span>
                                    )}
                                  </td>
                                )}
                              </tr>
                              {isExpanded && cachedFiles.length > 1 && (
                                <tr className="pq-manifest-subrow">
                                  <td colSpan={colSpan}>
                                    <div className="pq-manifest-subbox">
                                      <div className="pq-manifest-subhead">
                                        <span>共 {cachedFiles.length} 个源文件，可按需单文件下载</span>
                                        <button
                                          type="button"
                                          className="pq-manifest-dl-btn"
                                          disabled={materialDownloadingId === `${row.key}:__all__`}
                                          onClick={() => void handleMaterialSingleDownload(row.key)}
                                        >
                                          {materialDownloadingId === `${row.key}:__all__` ? (
                                            <Loader2 size={11} className="animate-spin" aria-hidden="true" />
                                          ) : (
                                            <Download size={11} aria-hidden="true" />
                                          )}
                                          <span>打包下载全部</span>
                                        </button>
                                      </div>
                                      <ul className="pq-manifest-sublist">
                                        {cachedFiles.map(file => {
                                          const dlToken = `${row.key}:${file.id}`;
                                          const isDownloadingThis = materialDownloadingId === dlToken;
                                          return (
                                            <li key={file.id} className="pq-manifest-subitem">
                                              <span className="pq-manifest-subitem-main">
                                                <span className={`pq-manifest-src-tag is-${file.source}`}>
                                                  {file.source_label}
                                                </span>
                                                <span className="pq-manifest-subitem-name" title={file.name}>
                                                  {file.name}
                                                </span>
                                                {file.size > 0 && (
                                                  <span className="pq-manifest-subitem-size tabular-nums">
                                                    {formatFileSize(file.size)}
                                                  </span>
                                                )}
                                              </span>
                                              <button
                                                type="button"
                                                className="pq-manifest-dl-btn"
                                                disabled={isDownloadingThis}
                                                onClick={() => void handleMaterialSingleDownload(row.key, file)}
                                              >
                                                {isDownloadingThis ? (
                                                  <Loader2 size={11} className="animate-spin" aria-hidden="true" />
                                                ) : (
                                                  <Download size={11} aria-hidden="true" />
                                                )}
                                                <span>下载</span>
                                              </button>
                                            </li>
                                          );
                                        })}
                                      </ul>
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
                </div>
              )}

              {/* 3. 精简关键节点与异常日志 */}
              <div className="tc-drawer__section-head">
                <span className="tc-drawer__section-title">
                  关键节点与异常日志（{business.length} 条）
                </span>
                {technical.length > 0 && (
                  <button
                    type="button"
                    className="wbx-btn wbx-btn--sm wbx-btn--ghost"
                    onClick={() => setShowTechnical(prev => !prev)}
                  >
                    {showTechnical ? '隐藏诊断' : `技术诊断（${technical.length}）`}
                  </button>
                )}
              </div>

              {business.length > 0 ? (
                <ol className="pq-compact-log-list">
                  {business.map((entry, index) => {
                    const isError = /ERROR/.test(entry.level || '');
                    const isWarn = /WARN/.test(entry.level || '');
                    const isSuccess = !isError && !isWarn && /完成|成功|已生成|归档|就绪/.test(entry.text || '');
                    const tone = isError ? 'error' : isWarn ? 'warn' : isSuccess ? 'success' : '';
                    return (
                      <li
                        key={`${entry.time || ''}:${index}`}
                        className={`pq-compact-log-item${tone ? ` is-${tone}` : ''}`}
                      >
                        <span className="pq-compact-log-dot" aria-hidden="true" />
                        <time className="pq-compact-log-time tabular-nums">{formatLogClock(entry.time) || '--:--:--'}</time>
                        <span className="pq-compact-log-text">{entry.text}</span>
                      </li>
                    );
                  })}
                </ol>
              ) : (
                <p className="tc-drawer__empty">暂无关键节点日志，资料下载明细见上方清单。</p>
              )}

              {showTechnical && technical.length > 0 && (
                <pre className="pq-drawer__tech-log">{technical.map(entry => entry.text).join('\n')}</pre>
              )}
            </div>
          )}

          {activeTab === 'review' && (
            <div className="pq-drawer__section">
              {done ? (
                <>
                  <p className="pq-drawer__hint">下载核算成品后，请在 Excel / WPS 中重新计算并核对最终实发金额。</p>
                  <PayrollReviewSummary review={reviewSummary} />
                </>
              ) : (
                <p className="pq-drawer__empty">当前批次尚未完成核算，完成后将在此自动汇总人数、单价缺失与风控复核明细。</p>
              )}
            </div>
          )}

          {activeTab === 'base-fee' && (() => {
            const matrix = (task.preparation?.result as any)?.base_delivery_fee_matrix as
              | { columns?: string[]; rows?: Array<Array<string | number | null>> }
              | undefined;
            const cols = Array.isArray(matrix?.columns) ? matrix!.columns! : [];
            const rows = Array.isArray(matrix?.rows) ? matrix!.rows! : [];
            return (
              <div className="pq-drawer__section">
                {cols.length > 0 && rows.length > 0 ? (
                  <div className="pq-manifest-box">
                    <div className="pq-manifest-head">
                      <span className="pq-manifest-title">
                        基础配送费矩阵（{rows.length} 个团队 × {Math.max(0, cols.length - 1)} 类订单标签）
                      </span>
                    </div>
                    <div className="pq-review-table-scroll">
                      <table className="pq-review-table">
                        <thead>
                          <tr>
                            {cols.map((col, idx) => (
                              <th key={`${col}-${idx}`}>{col}</th>
                            ))}
                          </tr>
                        </thead>
                        <tbody>
                          {rows.map((rowVals, rIdx) => (
                            <tr key={rIdx}>
                              {cols.map((_, cIdx) => {
                                const val = rowVals[cIdx];
                                return (
                                  <td
                                    key={cIdx}
                                    className={cIdx === 0 ? 'pq-review-td-team' : 'pq-review-td-mono tabular-nums'}
                                  >
                                    {val === null || val === undefined || val === '' ? '—' : String(val)}
                                  </td>
                                );
                              })}
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </div>
                ) : (
                  <p className="pq-drawer__empty">
                    {done
                      ? '当前批次暂无基础配送费矩阵数据（小象超市或历史旧批次不生成该矩阵）。'
                      : '当前批次尚未完成核算，完成后将在此展示各团队按订单标签汇总的基础配送费矩阵。'}
                  </p>
                )}
              </div>
            );
          })()}

          {(activeTab === 'refresh-price' || activeTab === 'exclude-problems') && (() => {
            const isPrice = activeTab === 'refresh-price';
            const runs = isPrice ? priceRuns : excludeRuns;
            const isRunningNow = isPrice ? isPriceBusy : isExcludeBusy;
            const localErr = isPrice ? localPriceError : localExcludeError;
            const label = isPrice ? '数据重刷' : '问题单剔除';
            return (
              <div className="pq-drawer__section">
                {isRunningNow && (
                  <div className="pq-drawer__live-banner" role="status" aria-live="polite">
                    <span className="pq-drawer__live-dot" aria-hidden="true" />
                    <span>
                      {isPrice
                        ? '正在拉取最新单价/支付绑定数据并回写工资表，日志将实时同步至此…'
                        : '正在解析问题单剔除附件并回写工资表，日志将实时同步至此…'}
                    </span>
                  </div>
                )}
                {localErr && (!runs.length || runs[0]?.status !== 'error') && (
                  <div className="pq-drawer__callout is-danger" role="alert">
                    <div className="pq-drawer__callout-copy">
                      <AlertTriangle size={14} aria-hidden="true" />
                      <span>最近一次{label}失败：{localErr}</span>
                    </div>
                  </div>
                )}
                <div className="tc-drawer__section-head">
                  <span className="tc-drawer__section-title">
                    {label}执行记录（共 {runs.length} 次）
                  </span>
                </div>
                {runs.length > 0 ? (
                  <div className="pq-post-runs">
                    {runs.map((run, runIndex) => {
                      const runNumber = runs.length - runIndex;
                      const runTone =
                        run.status === 'completed'
                          ? 'success'
                          : run.status === 'error'
                            ? 'error'
                            : 'active';
                      const runStatusLabel =
                        run.status === 'completed'
                          ? '已完成'
                          : run.status === 'error'
                            ? '失败'
                            : `执行中 ${run.progress ?? 0}%`;
                      const rawRunLogs = Array.isArray(run.logs) ? run.logs : [];
                      const runLogs = filterHighValueLogs(rawRunLogs);
                      const priceStats = isPrice ? run.stats : null;
                      const excludeSummary = !isPrice ? parseExcludeRunSummary(run.message) : null;
                      const nonZeroExcludeCats = excludeSummary
                        ? excludeSummary.categories.filter(c => c.extracted > 0 || c.excluded > 0)
                        : [];
                      const changedRiders = Array.isArray(priceStats?.changed_riders) ? priceStats!.changed_riders! : [];
                      const handleCopyChangedRiders = async () => {
                        if (!changedRiders.length) return;
                        const lines = [
                          ['团队名称', '骑手ID', '骑手姓名', '变动类型', '原单价', '新单价'].join('\t'),
                          ...changedRiders.map(r =>
                            [r.team, r.rider_id, r.rider_name, r.change_type, r.old_price, r.new_price].join('\t'),
                          ),
                        ];
                        const ok = await copyTextToClipboard(lines.join('\n'));
                        if (ok) {
                          setCopiedPriceRunId(run.id || String(runIndex));
                          window.setTimeout(() => setCopiedPriceRunId(null), 1800);
                        }
                      };
                      return (
                        <section key={run.id || runIndex} className="pq-post-run-card">
                          <header className="pq-post-run-head">
                            <div className="pq-post-run-title">
                              <span className={`wbx-pill ${toneClass(runTone)}`}>
                                {run.status === 'running' ? (
                                  <Loader2 size={11} className="animate-spin" aria-hidden="true" />
                                ) : (
                                  <span className="wbx-pill__dot" aria-hidden="true" />
                                )}
                                {runStatusLabel}
                              </span>
                              <strong>第 {runNumber} 次{label}</strong>
                              {run.attachment_name && (
                                <span className="pq-post-run-file" title={run.attachment_name}>
                                  附件：{run.attachment_name}
                                </span>
                              )}
                            </div>
                            <div className="pq-post-run-meta tabular-nums">
                              {run.created_at && <span>创建 {formatPayrollDateTime(run.created_at)}</span>}
                              {typeof run.elapsed_seconds === 'number' && (
                                <span>耗时 {payrollElapsed(run.elapsed_seconds)}</span>
                              )}
                            </div>
                          </header>

                          {/* 价格重刷结构化结果概览与变动明细 */}
                          {isPrice && priceStats && run.status === 'completed' && (
                            <div className="pq-price-result">
                              <div className="pq-price-kpis">
                                <div className={`pq-price-kpi${(priceStats.riders_filled ?? 0) > 0 ? ' is-ok' : ''}`}>
                                  <span>补齐无单价</span>
                                  <strong className="tabular-nums">
                                    {priceStats.riders_filled ?? 0} 人
                                    <em> / {priceStats.daily_filled ?? 0} 条</em>
                                  </strong>
                                </div>
                                <div className={`pq-price-kpi${(priceStats.riders_adjusted ?? 0) > 0 ? ' is-accent' : ''}`}>
                                  <span>调价变更</span>
                                  <strong className="tabular-nums">
                                    {priceStats.riders_adjusted ?? 0} 人
                                    <em> / {priceStats.daily_adjusted ?? 0} 条</em>
                                  </strong>
                                </div>
                                <div className={`pq-price-kpi${(priceStats.remaining_no_price_riders ?? 0) > 0 ? ' is-warn' : ' is-ok'}`}>
                                  <span>剩余无单价</span>
                                  <strong className="tabular-nums">{priceStats.remaining_no_price_riders ?? 0} 人</strong>
                                </div>
                                <div className="pq-price-kpi">
                                  <span>阶段耗时</span>
                                  <strong className="tabular-nums">
                                    拉取 {formatDurationCompact(priceStats.fetch_seconds)} · 总计 {formatDurationCompact(priceStats.total_seconds ?? priceStats.write_seconds)}
                                  </strong>
                                </div>
                                {typeof (priceStats as any).binding_changed === 'number' && (
                                  <>
                                    <div className={`pq-price-kpi${((priceStats as any).binding_improved ?? 0) > 0 ? ' is-ok' : ''}`}>
                                      <span>新增已绑定</span>
                                      <strong className="tabular-nums">{(priceStats as any).binding_improved ?? 0} 人</strong>
                                    </div>
                                    <div className={`pq-price-kpi${((priceStats as any).remaining_unbound ?? 0) > 0 ? ' is-warn' : ' is-ok'}`}>
                                      <span>重刷后未绑</span>
                                      <strong className="tabular-nums">{(priceStats as any).remaining_unbound ?? 0} 人</strong>
                                    </div>
                                  </>
                                )}
                              </div>

                              {Array.isArray((priceStats as any).changed_bindings) && (priceStats as any).changed_bindings.length > 0 && (
                                <div className="pq-price-changes" style={{ marginBottom: 8 }}>
                                  <div className="pq-price-changes-head">
                                    <span>支付绑定变动明细（共 {(priceStats as any).changed_bindings_total ?? (priceStats as any).changed_bindings.length} 人）</span>
                                  </div>
                                  <div className="pq-review-table-scroll">
                                    <table className="pq-review-table">
                                      <thead>
                                        <tr>
                                          <th>团队名称</th>
                                          <th>骑手 ID</th>
                                          <th>骑手姓名</th>
                                          <th>绑定状态变化</th>
                                        </tr>
                                      </thead>
                                      <tbody>
                                        {((priceStats as any).changed_bindings as any[]).map((item, idx) => (
                                          <tr key={`bd-${item.rider_id}-${idx}`}>
                                            <td className="pq-review-td-team" title={item.team}>{item.team || '—'}</td>
                                            <td className="pq-review-td-mono tabular-nums">{item.rider_id || '—'}</td>
                                            <td className="pq-review-td-name">{item.rider_name || '—'}</td>
                                            <td className="pq-price-delta">
                                              <span className="is-old">{item.old_status || '未绑定'}</span>
                                              <ArrowRight size={11} aria-hidden="true" />
                                              <span className="is-new">{item.new_status || '—'}</span>
                                            </td>
                                          </tr>
                                        ))}
                                      </tbody>
                                    </table>
                                  </div>
                                </div>
                              )}

                              {changedRiders.length > 0 ? (
                                <div className="pq-price-changes">
                                  <div className="pq-price-changes-head">
                                    <span>
                                      单价变动明细（共 {priceStats.changed_riders_total ?? changedRiders.length} 人
                                      {(priceStats.changed_riders_total ?? 0) > changedRiders.length
                                        ? `，展示前 ${changedRiders.length} 人`
                                        : ''}
                                      ）
                                    </span>
                                    <button
                                      type="button"
                                      className="pq-review-copy-mini"
                                      onClick={() => void handleCopyChangedRiders()}
                                    >
                                      {copiedPriceRunId === (run.id || String(runIndex)) ? <Check size={11.5} /> : <Copy size={11.5} />}
                                      <span>{copiedPriceRunId === (run.id || String(runIndex)) ? '已复制' : '复制明细'}</span>
                                    </button>
                                  </div>
                                  <div className="pq-review-table-scroll">
                                    <table className="pq-review-table">
                                      <thead>
                                        <tr>
                                          <th>团队名称</th>
                                          <th>骑手 ID</th>
                                          <th>骑手姓名</th>
                                          <th>类型</th>
                                          <th>单价变化</th>
                                        </tr>
                                      </thead>
                                      <tbody>
                                        {changedRiders.map((item, idx) => (
                                          <tr key={`${item.rider_id}-${idx}`}>
                                            <td className="pq-review-td-team" title={item.team}>{item.team || '—'}</td>
                                            <td className="pq-review-td-mono tabular-nums">{item.rider_id || '—'}</td>
                                            <td className="pq-review-td-name">{item.rider_name || '—'}</td>
                                            <td>
                                              <span className={`pq-review-tag ${item.change_type === '补齐' ? 'is-green' : 'is-blue'}`}>
                                                {item.change_type}
                                              </span>
                                            </td>
                                            <td className="pq-price-delta tabular-nums">
                                              <span className="is-old">{item.old_price}</span>
                                              <ArrowRight size={11} aria-hidden="true" />
                                              <span className="is-new">{item.new_price}</span>
                                            </td>
                                          </tr>
                                        ))}
                                      </tbody>
                                    </table>
                                  </div>
                                </div>
                              ) : (
                                <div className="pq-price-unchanged">
                                  <CheckCircle2 size={13.5} aria-hidden="true" />
                                  <span>本次核对全部骑手单价无变化。</span>
                                </div>
                              )}
                            </div>
                          )}

                          {/* 问题单剔除精简结构化结果概览 */}
                          {!isPrice && excludeSummary && run.status === 'completed' && (
                            <div className="pq-price-result">
                              <div className="pq-price-kpis">
                                <div className="pq-price-kpi">
                                  <span>提取规则</span>
                                  <strong className="tabular-nums">{excludeSummary.extracted} 条</strong>
                                </div>
                                <div className={`pq-price-kpi${excludeSummary.excluded > 0 ? ' is-ok' : ''}`}>
                                  <span>实际剔除</span>
                                  <strong className="tabular-nums">{excludeSummary.excluded} 条</strong>
                                </div>
                                {nonZeroExcludeCats.map(cat => (
                                  <div
                                    key={cat.name}
                                    className={`pq-price-kpi${cat.excluded > 0 ? ' is-accent' : ''}`}
                                  >
                                    <span>{cat.name}</span>
                                    <strong className="tabular-nums">
                                      {cat.excluded}
                                      <em> / {cat.extracted}</em>
                                    </strong>
                                  </div>
                                ))}
                              </div>
                            </div>
                          )}

                          {run.message && (!isPrice || !priceStats || run.status !== 'completed') && (isPrice || !excludeSummary || run.status !== 'completed') && (
                            <p className={`pq-post-run-summary is-${runTone}`}>{run.message}</p>
                          )}
                          {runLogs.length > 0 ? (
                            <ol className="pq-compact-log-list">
                              {runLogs.map((entry, idx) => {
                                const isError = /ERROR/.test(entry.level || '');
                                const isWarn = /WARN/.test(entry.level || '');
                                const isSuccess = /SUCCESS/.test(entry.level || '');
                                const tone = isError ? 'error' : isWarn ? 'warn' : isSuccess ? 'success' : '';
                                return (
                                  <li
                                    key={`${entry.time || ''}:${idx}`}
                                    className={`pq-compact-log-item${tone ? ` is-${tone}` : ''}`}
                                  >
                                    <span className="pq-compact-log-dot" aria-hidden="true" />
                                    <time className="pq-compact-log-time tabular-nums">
                                      {formatLogClock(entry.time) || '--:--:--'}
                                    </time>
                                    <span className="pq-compact-log-text">{entry.text}</span>
                                  </li>
                                );
                              })}
                            </ol>
                          ) : (
                            !priceStats && <p className="tc-drawer__empty">暂无详细节点日志。</p>
                          )}
                        </section>
                      );
                    })}
                  </div>
                ) : (
                  <p className="tc-drawer__empty">
                    {isPrice
                      ? '本批次尚未执行过价格重刷。在队列操作列点击「价格重刷」后，日志将单独记录在此。'
                      : '本批次尚未执行过问题单剔除。在队列操作列点击「问题单剔除」并选择附件后，日志将单独记录在此。'}
                  </p>
                )}
              </div>
            );
          })()}
        </div>
        {/* 7. 底部固定快捷操作栏 */}
        <footer className="pq-drawer__footer" aria-label="批次快捷操作">
          <div className="pq-drawer__footer-left">
            <button type="button" className="wbx-btn wbx-btn--sm wbx-btn--ghost" onClick={onClose}>
              关闭抽屉
            </button>
            <button
              type="button"
              className="wbx-btn wbx-btn--sm"
              onClick={() => {
                onClose();
                onOpenDeductions();
              }}
            >
              <SlidersHorizontal size={13} aria-hidden="true" />
              <span>扣款配置</span>
            </button>
            {onPermanentDelete && canDelete && (
              <button
                type="button"
                className="wbx-btn wbx-btn--sm wbx-btn--danger"
                disabled={busy}
                onClick={() => onPermanentDelete(task)}
              >
                <Trash2 size={13} aria-hidden="true" />
                <span>彻底删除</span>
              </button>
            )}
          </div>
          <div className="pq-drawer__footer-right">
            {task.status === 'waiting_confirmation' && onConfirmDeductions && (
              <button
                type="button"
                className="wbx-btn wbx-btn--primary wbx-btn--sm"
                disabled={busy}
                onClick={() => onConfirmDeductions(task)}
              >
                <Check size={13} aria-hidden="true" />
                <span>确认口径并继续</span>
              </button>
            )}
            {done && task.batch_id && (
              <button
                type="button"
                className="wbx-btn wbx-btn--primary wbx-btn--sm"
                disabled={busy}
                onClick={() => onDownload(task)}
              >
                <Download size={13} aria-hidden="true" />
                <span>下载工资表</span>
              </button>
            )}
            {retryable && (
              <button
                type="button"
                className="wbx-btn wbx-btn--primary wbx-btn--sm"
                disabled={busy}
                onClick={() => onRetry?.(task)}
              >
                <RotateCw size={12.5} aria-hidden="true" />
                <span>重新核算</span>
              </button>
            )}
            {running && (
              <button
                type="button"
                className="wbx-btn wbx-btn--danger wbx-btn--sm"
                disabled={busy || task.status === 'stopping'}
                onClick={() => onStop(task)}
              >
                <Square size={11.5} aria-hidden="true" />
                <span>
                  {task.status === 'stopping' ? '停止中' : task.status === 'queued' ? '取消排队' : '停止任务'}
                </span>
              </button>
            )}
          </div>
        </footer>
      </div>
    </WorkbenchDrawer>
  );
}
