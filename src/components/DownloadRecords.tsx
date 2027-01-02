import { taskGuidance } from '../lib/taskGuidance';
import React, { useEffect, useMemo, useRef, useState } from 'react';
import {
  Archive,
  ArchiveRestore,
  ArrowLeft,
  Calendar,
  ChevronRight,
  Download,
  ExternalLink,
  FolderOpen,
  Inbox,
  Loader2,
  RefreshCw,
  RotateCcw,
  Search,
  Square,
  Trash2,
  X,
} from 'lucide-react';
import { readDownloadResponse, saveDownloadBlob, downloadErrorMessage } from '../lib/outputDownload';
import {
  computeTaskElapsedSeconds,
  computeTaskProgressMeta,
  datasetGroup,
  formatTaskDuration,
  type DownloadFetch,
} from '../lib/downloadCenterLogic';
import type { RecordModule } from '../lib/downloadModules';
import { StatusHoverPopover } from './StatusHoverPopover';
import { WorkbenchDatePicker } from './WorkbenchDatePicker';
import { WorkbenchConfirmModal, WorkbenchToast, type ToastNotice } from './WorkbenchFeedback';
import { SkeletonRows } from './SkeletonRows';
import { EmptyState } from './EmptyState';
import { TaskDetailDrawer, type TaskDetailItem, type TaskDetailTab } from './TaskDetailDrawer';
import type { DownloadReviewSummaryData } from './DownloadReviewSummary';
import { taskTone, toneClass } from '../lib/statusSemantics';
import {
  buildTaskProgressPopoverData,
  canOpenTaskResultDirectory,
  canPermanentlyDeleteTask,
  cleanTaskTitle,
  computeDatePresetRange,
  computeTaskDiagnosticNote,
  formatCitiesCompact,
  formatCompactTimestamp,
  formatPeriodCompact,
  formatTaskContentDisplay,
  matchesTaskStatusFilter,
  platformTone,
  resolveTaskPrimaryAction,
  sortTaskDisplayRecords,
  summarizeTaskBatchSelection,
  type TaskAuthSystem,
  type TaskCenterSortKey,
  type TaskDatePreset,
} from '../lib/taskCenterDisplay';
import { usePlatformAuthSnapshot } from '../lib/demoMode';
import type { TaskReturnTarget } from '../lib/taskWorkflow';
import { buildTaskListFingerprint, computeAdaptivePollDelay } from '../lib/perfUtils';
interface File {
  id: string;
  run_id?: string;
  name: string;
  city?: string;
  bytes: number;
  available?: boolean;
  unavailable_reason?: string;
}

type Task = TaskDetailItem;

const API = '/api/workbench/task-center';
const ACTIVE = new Set(['queued', 'running', 'waiting_login', 'waiting_manual', 'cancelling', 'preparing', 'stopping']);
const pollErrorMessage = (error: unknown) => {
  const name = (error as { name?: string })?.name || '';
  const text = String((error as { message?: string })?.message || '');
  if (
    name === 'TimeoutError' ||
    name === 'AbortError' ||
    /timed out|timeout|aborted|signal is aborted/i.test(text)
  ) {
    return '后台同步繁忙，恢复后自动刷新。';
  }
  if (error instanceof TypeError) return '后台连接暂时中断，恢复后自动刷新。';
  return downloadErrorMessage(error);
};
const KINDS: Record<string, string> = {
  download: '资料下载',
  generate: '业务报表',
};
const SYSTEMS: Record<string, string> = {
  fengshen: '风神',
  lanorange_mdr: '蓝橙',
  baize: '商翼',
  xiaoxiang: '灯塔',
};

export function DownloadRecords({
  apiFetch,
  workspaceId,
  selectedRunId,
  onOpenAttempt,
  execution,
  reviewSummary,
  datasetLabel,
  refreshVersion = 0,
  recordModule,
  onNavigateGenerate,
  onNavigatePayroll,
  onOpenPrice,
  onOpenFengshenLogin,
  onRetryTask,
  initialRunId,
  initialFocusRun,
  onInitialFocusHandled,
  highlightTaskId,
  onHighlightHandled,
  returnTarget,
  onReturnSource,
  visible = true,
}: {
  visible?: boolean;
  initialRunId?: string;
  initialFocusRun?: Record<string, any> | null;
  onInitialFocusHandled?: () => void;
  highlightTaskId?: string;
  onHighlightHandled?: () => void;
  returnTarget?: TaskReturnTarget | null;
  onReturnSource?: () => void;
  apiFetch: DownloadFetch;
  workspaceId: string;
  selectedRunId: string;
  onOpenAttempt: (id: string) => void;
  execution: React.ReactNode;
  reviewSummary?: DownloadReviewSummaryData | null;
  datasetLabel: (id: string) => string;
  refreshVersion?: number;
  unified?: boolean;
  recordModule?: RecordModule;
  onNavigateGenerate?: (cities: string[], start: string, end: string) => void;
  onNavigatePayroll?: () => void;
  onOpenPrice?: (view: 'approval' | 'price-export', id?: string) => void;
  onOpenFengshenLogin?: () => void;
  onRetryTask?: (task: TaskDetailItem) => void;
}) {
  const api = useRef(apiFetch);
  api.current = apiFetch;
  const [records, setRecords] = useState<Task[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);
  const [pages, setPages] = useState(1);
  const [counts, setCounts] = useState<Record<string, number>>({});
  const [search, setSearch] = useState('');
  const [query, setQuery] = useState('');
  const [status, setStatus] = useState('');
  const [system, setSystem] = useState('');
  const [kind, setKind] = useState('');
  const [sortKey, setSortKey] = useState<TaskCenterSortKey>('created_desc');
  const [from, setFrom] = useState('');
  const [to, setTo] = useState('');
  const [dateMenuOpen, setDateMenuOpen] = useState(false);
  const [archived, setArchived] = useState(false);
  const [selected, setSelected] = useState<string[]>([]);
  const [focused, setFocused] = useState<Task | null>(null);
  const [detailTab, setDetailTab] = useState<TaskDetailTab>('history');
  const [version, setVersion] = useState(0);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [toast, setToast] = useState<ToastNotice | null>(null);
  const [pollError, setPollError] = useState('');
  const [confirm, setConfirm] = useState<Task[] | null>(null);
  const [deleteTargets, setDeleteTargets] = useState<Task[] | null>(null);
  const [deleteFiles, setDeleteFiles] = useState(true);
  const [pulsingTaskId, setPulsingTaskId] = useState('');
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [syncMs, setSyncMs] = useState(() => Date.now());
  const auth = usePlatformAuthSnapshot();

  const dateMenuRef = useRef<HTMLDivElement | null>(null);
  const busyRef = useRef(false);
  const focusRef = useRef<Task | null>(null);
  const selectedRef = useRef<string[]>([]);
  focusRef.current = focused;
  selectedRef.current = selected;

  const pushToast = (text: string, tone: ToastNotice['tone'] = 'success') => {
    setToast({ id: Date.now() + Math.random(), tone, text });
  };

  useEffect(() => {
    if (!dateMenuOpen) return;
    const onOutside = (event: MouseEvent) => {
      if (dateMenuRef.current && !dateMenuRef.current.contains(event.target as Node)) {
        setDateMenuOpen(false);
      }
    };
    const onEsc = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setDateMenuOpen(false);
    };
    document.addEventListener('mousedown', onOutside);
    window.addEventListener('keydown', onEsc);
    return () => {
      document.removeEventListener('mousedown', onOutside);
      window.removeEventListener('keydown', onEsc);
    };
  }, [dateMenuOpen]);

  const reset = () => {
    setPage(1);
    setSelected([]);
    setFocused(null);
  };

  useEffect(() => {
    const timer = setTimeout(() => {
      setQuery(search);
      setPage(1);
      setSelected([]);
    }, 300);
    return () => clearTimeout(timer);
  }, [search]);

  const hasLoadedRecordsRef = useRef(false);
  const pollFingerprintRef = useRef('');
  const forceFreshRef = useRef(true);
  const consecutivePollErrorsRef = useRef(0);
  const knownRecordsRef = useRef<Map<string, Task>>(new Map());
  const optimisticPendingRef = useRef<Map<string, { task: Task; expiresAt: number }>>(new Map());
  const allTabRecordsRef = useRef<Task[]>([]);
  const tabSnapshotRef = useRef<
    Map<string, { records: Task[]; total: number; pages: number; page: number }>
  >(new Map());

  const baseFilterKey = `${workspaceId}|${recordModule || ''}|${archived ? 1 : 0}|${query}|${system}|${kind}|${from}|${to}|${pageSize}`;
  const prevBaseFilterKeyRef = useRef(baseFilterKey);
  if (prevBaseFilterKeyRef.current !== baseFilterKey) {
    prevBaseFilterKeyRef.current = baseFilterKey;
    tabSnapshotRef.current.clear();
    knownRecordsRef.current.clear();
    allTabRecordsRef.current = [];
  }

  const buildOptimisticTask = (raw: Record<string, any>, fallbackTitle = '后台任务'): Task | null => {
    const GENERATOR_IDS = new Set(['payment_binding', 'abnormal_followup', 'abnormal_riders']);
    const runId = String(raw?.id || '').trim();
    if (!runId) return null;
    const nowIso = new Date().toISOString();
    const datasets: string[] = Array.isArray(raw.datasets) ? raw.datasets.map(String) : [];
    const cities: string[] = Array.isArray(raw.cities) ? raw.cities.map(String) : [];
    const kindGuess =
      raw.kind ||
      (datasets.some(d => GENERATOR_IDS.has(d)) ? 'generate' : 'download');
    const statusGuess = String(raw.status || 'queued');
    const totalItems = Number(raw.total_items || raw.items?.length || 1) || 1;
    return {
      id: runId,
      kind: kindGuess,
      title: raw.title || fallbackTitle,
      cities,
      datasets,
      start: String(raw.start || ''),
      end: String(raw.end || ''),
      status: statusGuess,
      created_at: String(raw.created_at || nowIso),
      updated_at: String(raw.last_activity_at || raw.created_at || nowIso),
      elapsed_seconds: 0,
      files: Array.isArray(raw.files) ? raw.files : [],
      source_files: [],
      available_files: Array.isArray(raw.files) ? raw.files.length : 0,
      failed_items: 0,
      completed_items: 0,
      total_items: totalItems,
      member_ids: [runId],
      attempts: [{ id: runId, status: statusGuess }],
      action_run_id: runId,
    };
  };

  useEffect(() => {
    const onTaskSubmitted = (ev: Event) => {
      const detail = (ev as CustomEvent<{ id?: string; name?: string; runs?: Array<Record<string, any>> }>).detail;
      const rawRuns = Array.isArray(detail?.runs) && detail.runs.length > 0
        ? detail.runs
        : detail?.id
          ? [{ id: detail.id, title: detail.name || '新提交任务' }]
          : [];
      const optimisticTasks: Task[] = [];
      for (const raw of rawRuns) {
        const optimistic = buildOptimisticTask(raw, detail?.name || '后台任务');
        if (!optimistic) continue;
        optimisticTasks.push(optimistic);
        optimisticPendingRef.current.set(optimistic.id, {
          task: optimistic,
          expiresAt: Date.now() + 15000,
        });
        knownRecordsRef.current.set(optimistic.id, optimistic);
      }
      if (optimisticTasks.length > 0 && !archived) {
        setRecords(previous => {
          const existingIds = new Set(previous.map(r => r.id));
          const toAdd = optimisticTasks.filter(t => !existingIds.has(t.id));
          if (!toAdd.length) return previous;
          return [...toAdd, ...previous];
        });
        setCounts(prev => ({
          ...prev,
          all: (prev.all || 0) + optimisticTasks.length,
          active: (prev.active || 0) + optimisticTasks.length,
        }));
        setSyncMs(Date.now());
        setNowMs(Date.now());
      }
      forceFreshRef.current = true;
      pollFingerprintRef.current = '';
      tabSnapshotRef.current.clear();
      setVersion(v => v + 1);
    };
    window.addEventListener('workbench:task-submitted', onTaskSubmitted);
    return () => window.removeEventListener('workbench:task-submitted', onTaskSubmitted);
  }, [archived]);

  useEffect(() => {
    if (visible) {
      forceFreshRef.current = true;
    }
  }, [visible, version, refreshVersion]);

  useEffect(() => {
    if (!visible) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const poll = async (forceFresh = false) => {
      if (controller.signal.aborted || document.visibilityState !== 'visible') return;
      const shouldForceFresh = forceFresh || forceFreshRef.current;
      forceFreshRef.current = false;
      let anyActive = false;
      try {
        const params = new URLSearchParams({
          page: String(page),
          page_size: String(pageSize),
          q: query,
          status,
          system,
          kind,
          from,
          to,
          archived: archived ? '1' : '0',
          module: recordModule || '',
          focus: focusRef.current?.id || '',
        });
        if (shouldForceFresh) {
          params.set('fresh', '1');
        }
        const response = await api.current(`${API}?${params}`, {
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(45000)]),
        });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || '任务列表暂不可读');
        if (controller.signal.aborted) return;
        const serverIncoming: Task[] = Array.isArray(data.records) ? data.records : [];
        const serverIds = new Set(serverIncoming.map(r => r.id));
        const nowTs = Date.now();
        const preservedOptimistic: Task[] = [];
        for (const [optId, entry] of optimisticPendingRef.current.entries()) {
          if (serverIds.has(optId) || entry.expiresAt <= nowTs) {
            optimisticPendingRef.current.delete(optId);
          } else if (!archived && page === 1 && !query && (!status || status === 'active')) {
            preservedOptimistic.push(entry.task);
          }
        }
        const incoming: Task[] =
          preservedOptimistic.length > 0
            ? [...preservedOptimistic, ...serverIncoming]
            : serverIncoming;
        consecutivePollErrorsRef.current = 0;
        if (status === '' && (data.page || page) === 1) {
          allTabRecordsRef.current = incoming;
        }
        for (const item of incoming) {
          knownRecordsRef.current.set(item.id, item);
        }
        tabSnapshotRef.current.set(`${baseFilterKey}|${status}|${data.page || page}`, {
          records: incoming,
          total: data.total,
          pages: data.pages,
          page: data.page || page,
        });
        anyActive = incoming.some(r => ACTIVE.has(r.status)) || (data.counts?.active || 0) > 0;
        const serverHasLive =
          incoming.length > 0 || (data.counts?.all || 0) > 0 || (data.counts?.archived || 0) > 0;
        hasLoadedRecordsRef.current = true;
        const nextFingerprint = buildTaskListFingerprint(
          incoming,
          data.counts || {},
          `${status}|${pageSize}|${data.total}|${data.pages}|${data.page}|${serverHasLive ? 1 : 0}|${data.focused?.id || ''}|${data.focused?.status || ''}|${(data.warnings || []).join(';')}`,
        );
        if (shouldForceFresh || nextFingerprint !== pollFingerprintRef.current) {
          pollFingerprintRef.current = nextFingerprint;
          setRecords(previous => {
            if (!selectedRef.current.length) return incoming;
            const incomingById = new Map(incoming.map((next: Task) => [next.id, next]));
            const prevIds = new Set(previous.map(r => r.id));
            const brandNew = incoming.filter((next: Task) => !prevIds.has(next.id));
            const merged = previous.map(r => incomingById.get(r.id) || r);
            return [...brandNew, ...merged];
          });
          setSyncMs(Date.now());
          setNowMs(Date.now());
          setTotal(data.total);
          setPages(data.pages);
          if (serverHasLive) {
            setPage(data.page);
          }
          setCounts(data.counts);
          setPollError((data.warnings || []).join('；'));
          setFocused(previous =>
            previous
              ? data.focused?.id === previous.id
                ? data.focused
                : incoming.find((r: Task) => r.id === previous.id) || previous
              : null,
          );
        } else {
          setPollError((data.warnings || []).join('；'));
        }
        setLoading(false);
      } catch (e) {
        if (!controller.signal.aborted) {
          consecutivePollErrorsRef.current += 1;
          if (consecutivePollErrorsRef.current >= 2 || !hasLoadedRecordsRef.current) {
            setPollError(pollErrorMessage(e));
          }
          setLoading(false);
        }
      }
      if (!controller.signal.aborted) {
        const delay = computeAdaptivePollDelay({
          hasActiveTasks: anyActive || optimisticPendingRef.current.size > 0,
          isDocumentVisible: document.visibilityState === 'visible',
          isViewActive: true,
          activeMs: 1200,
          idleMs: 3000,
        });
        if (delay !== null) {
          timer = setTimeout(
            () => void poll(false),
            delay,
          );
        }
      }
    };
    const onVisibility = () => {
      clearTimeout(timer);
      if (document.visibilityState === 'visible') void poll(true);
    };
    // Only show skeleton loading state on the very first fetch so returning to Task Center never flashes.
    if (!hasLoadedRecordsRef.current) {
      setLoading(true);
    }
    void poll(false);
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      controller.abort();
      clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [visible, page, pageSize, query, status, system, kind, from, to, archived, recordModule, version, refreshVersion, baseFilterKey]);

  // 真实登录后立即切回后台实时数据并刷新一次，清除本地演示焦点
  const prevLoggedInRef = useRef(auth.anyLoggedIn);
  useEffect(() => {
    if (auth.anyLoggedIn && !prevLoggedInRef.current) {
      setSelected([]);
      setFocused(null);
      setConfirm(null);
      setDeleteTargets(null);
      setPage(1);
      setVersion(v => v + 1);
    }
    prevLoggedInRef.current = auth.anyLoggedIn;
  }, [auth.anyLoggedIn]);

  const effectiveRecords = useMemo(
    () =>
      sortTaskDisplayRecords(
        records.filter(r => matchesTaskStatusFilter(r.status, status)),
        sortKey,
      ),
    [records, status, sortKey],
  );
  const effectiveTotal = total;
  const effectivePages = pages;
  const effectivePage = page;
  const effectiveCounts = counts;

  // 同步抽屉内展示的任务对象
  const activeFocused = useMemo(() => {
    if (!focused) return null;
    const inPage = effectiveRecords.find(r => r.id === focused.id);
    return inPage || focused;
  }, [focused, effectiveRecords]);

  const hasActiveTasks = useMemo(
    () => effectiveRecords.some(r => ACTIVE.has(r.status)) || (activeFocused ? ACTIVE.has(activeFocused.status) : false),
    [effectiveRecords, activeFocused],
  );
  const focusedTaskIsActive = Boolean(activeFocused && ACTIVE.has(activeFocused.status));
  useEffect(() => {
    if (!visible || (!hasActiveTasks && !focusedTaskIsActive)) return;
    // Only tick at 1s when the detail drawer is open on an active task; otherwise gently refresh every 30s.
    const cadenceMs = focusedTaskIsActive ? 1000 : 30000;
    const id = setInterval(() => {
      if (document.visibilityState === 'visible') {
        setNowMs(Date.now());
      }
    }, cadenceMs);
    return () => clearInterval(id);
  }, [visible, hasActiveTasks, focusedTaskIsActive]);

  useEffect(() => {
    if (!initialRunId) return;
    const record = effectiveRecords.find(
      r => (r.member_ids || []).includes(initialRunId) || r.action_run_id === initialRunId || r.id === initialRunId,
    );
    if (record) {
      setDetailTab('history');
      setFocused(record);
      onInitialFocusHandled?.();
      return;
    }
    const pendingTask = optimisticPendingRef.current.get(initialRunId)?.task;
    const synthetic =
      pendingTask ||
      (initialFocusRun && initialFocusRun.id === initialRunId
        ? buildOptimisticTask(initialFocusRun)
        : null);
    if (synthetic) {
      optimisticPendingRef.current.set(synthetic.id, {
        task: synthetic,
        expiresAt: Date.now() + 15000,
      });
      knownRecordsRef.current.set(synthetic.id, synthetic);
      if (!archived) {
        setRecords(previous => (previous.some(r => r.id === synthetic.id) ? previous : [synthetic, ...previous]));
      }
      setDetailTab('history');
      setFocused(synthetic);
      onInitialFocusHandled?.();
    }
  }, [initialRunId, initialFocusRun, effectiveRecords, archived, onInitialFocusHandled]);

  useEffect(() => {
    if (!highlightTaskId) return;
    const matched = effectiveRecords.find(
      r => (r.member_ids || []).includes(highlightTaskId) || r.action_run_id === highlightTaskId || r.id === highlightTaskId,
    );
    if (!matched) return;
    setPulsingTaskId(matched.id);
    onHighlightHandled?.();
    const scrollTimer = setTimeout(() => {
      const rowEl = document.querySelector(`tr[data-task-row-id="${CSS.escape(matched.id)}"]`);
      if (rowEl && typeof rowEl.scrollIntoView === 'function') {
        rowEl.scrollIntoView({ behavior: 'smooth', block: 'center' });
      }
    }, 80);
    const clearTimer = setTimeout(() => {
      setPulsingTaskId(curr => (curr === matched.id ? '' : curr));
    }, 3200);
    return () => {
      clearTimeout(scrollTimer);
      clearTimeout(clearTimer);
    };
  }, [highlightTaskId, effectiveRecords, onHighlightHandled]);

  const rawTitle = (r: Task) => r.title || r.datasets.map(datasetLabel).join('、').replaceAll('（生成表）', '');
  const platform = (r: Task) =>
    [...new Set(r.datasets.map(id => SYSTEMS[datasetGroup(id)]))].filter(Boolean).join(' / ') || '风神';
  const kindLabel = (k: string) => KINDS[k] || '资料下载';

  const openDetail = (r: Task, preferredTab?: TaskDetailTab) => {
    const nextTab: TaskDetailTab = preferredTab || 'history';
    setDetailTab(nextTab);
    setFocused(r);
    if (r.action_run_id) {
      onOpenAttempt(r.action_run_id);
    }
  };

  const request = async (url: string, payload?: unknown) => {
    const response = await api.current(
      url,
      payload === undefined
        ? { signal: AbortSignal.timeout(120000) }
        : {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
            signal: AbortSignal.timeout(120000),
          },
    );
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      throw new Error(data.detail || '操作未完成，请重试');
    }
    return response;
  };

  const act = async (work: () => Promise<void>) => {
    if (busyRef.current) return;
    busyRef.current = true;
    setBusy(true);
    setError('');
    try {
      await work();
    } catch (e) {
      const msg = downloadErrorMessage(e);
      setError(msg);
      pushToast(msg, 'error');
    } finally {
      busyRef.current = false;
      setBusy(false);
    }
  };

  const download = (r: Task, file?: File, sources = false) =>
    act(async () => {
      const url = file
        ? `/api/fengshen-downloads/runs/${file.run_id || r.id}/files/${file.id}`
        : `/api/fengshen-downloads/records/${r.id}/bundle${sources ? '?purpose=sources' : ''}`;
      let filename = file?.name || `${sources ? '来源' : '结果'}_${r.id.slice(0, 8)}.zip`;
      const response = await request(url);
      const disposition = response.headers.get('content-disposition') || '';
      const encoded = /filename\*=UTF-8''([^;]+)/i.exec(disposition)?.[1];
      if (encoded) {
        try {
          const actual = decodeURIComponent(encoded);
          if (actual && !/[\\/\x00-\x1f]/.test(actual)) filename = actual;
        } catch {
          // fallback
        }
      }
      saveDownloadBlob(await readDownloadResponse(response, filename), filename);
      pushToast('已发起文件保存，请在浏览器下载记录中确认。');
    });

  const downloadResult = (r: Task) => {
    const avail = r.files.filter(f => f.available !== false);
    void download(r, avail.length === 1 ? avail[0] : undefined);
  };

  const stopTask = (r: Task) =>
    void act(async () => {
      await request(`${API}/stop`, { id: r.id });
      setVersion(v => v + 1);
      pushToast('已请求停止，确认停止前任务保留在列表。', 'info');
    });

  const batchStopTasks = (ids: string[]) =>
    void act(async () => {
      if (!ids.length) return;
      const targetSet = new Set(ids);
      const targets = effectiveRecords.filter(r => targetSet.has(r.id));
      for (const item of targets) {
        await request(`${API}/stop`, { id: item.id });
      }
      setSelected([]);
      setVersion(v => v + 1);
      pushToast(`已提交 ${targets.length} 项任务的停止请求。`, 'info');
    });

  const handleOpenAuth = (authSys: TaskAuthSystem) => {
    if (authSys === 'fengshen' && onOpenFengshenLogin) {
      onOpenFengshenLogin();
      return;
    }
    window.dispatchEvent(new CustomEvent('workbench:connections', { detail: authSys }));
  };

  const handleRetryTask = (r: Task) => {
    if (onRetryTask) {
      setFocused(null);
      onRetryTask(r);
      return;
    }
    pushToast('请返回对应采集平台重新发起该任务。', 'info');
  };

  const copyPathText = async (text: string) => {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      try {
        await navigator.clipboard.writeText(text);
        return;
      } catch {
        // fallback below for non-secure HTTP LAN contexts
      }
    }
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    document.execCommand('copy');
    document.body.removeChild(ta);
  };

  const showDirectory = async (r?: Task, scope: 'result' | 'manifest' = 'result') => {
    setError('');
    try {
      const openDirect = async (recordId?: string) => {
        const body: Record<string, string> = {};
        if (recordId) body.record_id = recordId;
        if (scope === 'manifest') body.scope = 'manifest';
        const res = await api.current(`${API}/directory/open`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
          signal: AbortSignal.timeout(15000),
        });
        const data = await res.json().catch(() => ({}));
        return { ok: res.ok, status: res.status, data };
      };

      let result = await openDirect(r?.id);
      let fallbackRoot = false;

      if (!result.ok && result.status === 404 && r?.id && scope === 'result') {
        result = await openDirect(undefined);
        fallbackRoot = true;
      }

      if (result.ok) {
        const openedPath = typeof result.data?.path === 'string' ? result.data.path : '';
        if (openedPath) {
          copyPathText(openedPath).catch(() => {});
        }
        const dirLabel = scope === 'manifest' ? '下载清单目录' : '成品目录';
        pushToast(
          fallbackRoot
            ? `该任务尚无独立成品目录，已打开系统生成根目录${openedPath ? `（已复制路径：${openedPath}）` : ''}`
            : `已打开本地${dirLabel}${openedPath ? `（已复制路径：${openedPath}）` : ''}`,
        );
        return;
      }

      // 非 Windows 主机或局域网访问无法直接唤起资源管理器时，静默复制目录路径并提示，不弹抽屉
      if (result.status === 400 || result.status === 403) {
        try {
          const params = new URLSearchParams();
          if (r && !fallbackRoot) params.set('record_id', r.id);
          if (scope === 'manifest') params.set('scope', 'manifest');
          const qs = params.toString();
          const infoRes = await api.current(
            `${API}/directory${qs ? `?${qs}` : ''}`,
            { signal: AbortSignal.timeout(10000) },
          );
          const info = await infoRes.json().catch(() => null);
          if (infoRes.ok && info?.path) {
            await copyPathText(info.path);
            pushToast(`当前环境无法直接唤起目录，已复制路径：${info.path}`, 'info');
            return;
          }
        } catch {
          // fall through to toast below
        }
      }

      const msg = result.data?.detail || '打开本地目录失败，请稍后重试';
      setError(msg);
      pushToast(msg, 'error');
    } catch (e) {
      const msg = downloadErrorMessage(e);
      setError(msg);
      pushToast(msg, 'error');
    }
  };

  const changeVisibility = (rows: Task[]) =>
    act(async () => {
      await request(`${API}/visibility`, { ids: rows.map(r => r.id), restore: archived, stop_first: true });
      setConfirm(null);
      setSelected([]);
      setFocused(null);
      setVersion(v => v + 1);
      pushToast(
        archived
          ? `已恢复 ${rows.length} 个任务，所有同事同步可见。`
          : '已提交移出请求，进行中任务确认停止后移出。文件保留，可在「已移出」恢复。',
      );
    });

  const openPermanentDelete = (rows: Task[]) => {
    const deletable = rows.filter(canPermanentlyDeleteTask);
    if (!deletable.length) {
      pushToast('进行中或排队中的任务请先停止后再彻底删除。', 'info');
      return;
    }
    if (deletable.length < rows.length) {
      pushToast(`已自动跳过 ${rows.length - deletable.length} 项进行中任务，仅对已结束任务执行彻底删除。`, 'info');
    }
    setDeleteFiles(true);
    setDeleteTargets(deletable);
  };

  const permanentDelete = (rows: Task[]) =>
    act(async () => {
      const targetIds = new Set(rows.map(r => r.id));
      await request(`${API}/delete`, {
        ids: rows.map(r => r.id),
        delete_files: deleteFiles,
      });
      if (focused && targetIds.has(focused.id)) setFocused(null);
      setDeleteTargets(null);
      setSelected(prev => prev.filter(id => !targetIds.has(id)));
      setVersion(v => v + 1);
      pushToast(
        deleteFiles
          ? `已彻底删除 ${rows.length} 个任务并清理本地结果目录。`
          : `已彻底删除 ${rows.length} 个任务记录（本地文件已保留）。`,
      );
    });

  const chosen = effectiveRecords.filter(r => selected.includes(r.id));
  const deletableChosen = chosen.filter(canPermanentlyDeleteTask);
  const batchSummary = useMemo(() => summarizeTaskBatchSelection(chosen), [chosen]);
  const context = (r: Task) => ({
    status: r.status,
    kind: r.kind,
    availableFiles: r.available_files,
    failedItems: r.failed_items,
    summaryIssue: r.summary_issue,
  });
  const openPrice = (r: Task) => {
    setFocused(null);
    onOpenPrice?.(r.kind as 'approval' | 'price-export', r.price_id);
  };

  return (
    <div className="wbx-tc-shell" data-workspace-id={workspaceId}>
      <section className="tc-center wbx-taskcenter" aria-label="任务中心列表">
        {/* 1. 与兼职核算统一的卡片顶栏 */}
        <header className="wbx-tc-topbar">
          <div className="wbx-tc-topbar__left">
            {returnTarget && onReturnSource && !archived && (
              <button
                type="button"
                className="wbx-tc-return-btn"
                onClick={onReturnSource}
                title={`一键返回${returnTarget.label.replace(/^返回/, '')}`}
              >
                <ArrowLeft size={13.5} aria-hidden="true" />
                <span>{returnTarget.label}</span>
              </button>
            )}
            <h3 className="wbx-tc-title">
              <span>{archived ? '已移出任务' : '任务中心'}</span>
              <span className="wbx-tc-title__count tabular-nums">{effectiveCounts.all || 0}</span>
            </h3>
          </div>

        <div className="wbx-tc-topbar__right">
          {!archived && (
            <button
              type="button"
              className="wbx-btn wbx-btn--sm"
              disabled={busy}
              onClick={() =>
                void act(async () => {
                  const params = new URLSearchParams({
                    q: query,
                    system,
                    kind,
                    from,
                    to,
                    module: recordModule || '',
                  });
                  const response = await request(`${API}/organize-preview?${params}`);
                  const data = await response.json();
                  if (data.records.length) setConfirm(data.records);
                  else pushToast('当前筛选范围内没有可整理的已完成任务。', 'info');
                })
              }
            >
              整理已完成
            </button>
          )}
          <button type="button" className="wbx-btn wbx-btn--sm" disabled={busy} onClick={() => void showDirectory()}>
            <FolderOpen size={14} aria-hidden="true" />
            <span>生成根目录</span>
          </button>
          <button
            type="button"
            className={`wbx-btn wbx-btn--sm${archived ? ' wbx-btn--secondary' : ''}`}
            onClick={() => {
              setArchived(!archived);
              reset();
            }}
          >
            <Archive size={13.5} aria-hidden="true" />
            <span>{archived ? '返回列表' : '已移出'}</span>
          </button>
          <button
            type="button"
            className="wbx-btn wbx-btn--sm"
            aria-label="刷新任务列表"
            title="刷新任务列表"
            onClick={() => {
              setVersion(v => v + 1);
            }}
          >
            <RefreshCw size={13} aria-hidden="true" />
            <span>刷新</span>
          </button>
          </div>
        </header>

        {/* 2. 页签与筛选合并单行工具栏（左侧 5 个状态页签 + 右侧搜索/平台/类型/日期/排序/刷新） */}
        <div className="wbx-taskcenter__filters">
          <div className="wbx-tc-tabs" role="tablist" aria-label="任务状态">
            {(
              [
                ['', '全部', 'all'],
                ['active', '进行中', 'active'],
                ['attention', '待处理', 'attention'],
                ['success', '已完成', 'success'],
                ['stopped', '已停止', 'stopped'],
              ] as const
            ).map(([key, label, count]) => (
              <button
                key={key}
                type="button"
                role="tab"
                aria-selected={status === key}
                className={`wbx-tc-tab${status === key ? ' is-active' : ''}`}
                onClick={() => {
                  if (status === key) return;
                  setStatus(key);
                  reset();
                  pollFingerprintRef.current = '';
                  const tabCount = effectiveCounts[count];
                  const cachedTab = tabSnapshotRef.current.get(`${baseFilterKey}|${key}|1`);
                  const sourcePool =
                    allTabRecordsRef.current.length > knownRecordsRef.current.size
                      ? allTabRecordsRef.current
                      : Array.from(knownRecordsRef.current.values());
                  if (tabCount === 0) {
                    setRecords([]);
                    setTotal(0);
                    setPages(1);
                  } else if (cachedTab) {
                    setRecords(cachedTab.records);
                    setTotal(cachedTab.total);
                    setPages(cachedTab.pages);
                  } else {
                    const optimistic = sourcePool
                      .filter(r => matchesTaskStatusFilter(r.status, key))
                      .sort((a, b) =>
                        (b.created_at || '').localeCompare(a.created_at || '') || b.id.localeCompare(a.id),
                      )
                      .slice(0, pageSize);
                    setRecords(optimistic);
                    if (typeof tabCount === 'number') {
                      setTotal(tabCount);
                      setPages(Math.max(1, Math.ceil(tabCount / pageSize)));
                    }
                  }
                }}
              >
                <span>{label}</span>
                <span className="wbx-tc-tab__count tabular-nums">{effectiveCounts[count] || 0}</span>
              </button>
            ))}
          </div>

          <div className="wbx-tc-filter-controls">
            <label className="wbx-tc-search">
              <Search size={13.5} aria-hidden="true" />
              <input
                value={search}
                onChange={e => setSearch(e.target.value)}
                placeholder="搜索名称、城市或单号"
                aria-label="搜索任务"
              />
            </label>

            {!recordModule && (
              <>
                <select
                  className="wb-select wbx-tc-select"
                  aria-label="筛选平台"
                  value={system}
                  onChange={e => {
                    setSystem(e.target.value);
                    reset();
                  }}
                >
                  <option value="">全部平台</option>
                  {Object.entries(SYSTEMS).map(([key, label]) => (
                    <option key={key} value={key}>
                      {label}
                    </option>
                  ))}
                </select>
                <select
                  className="wb-select wbx-tc-select"
                  aria-label="筛选任务类型"
                  value={kind}
                  onChange={e => {
                    setKind(e.target.value);
                    reset();
                  }}
                >
                  <option value="">全部类型</option>
                  {Object.entries(KINDS).map(([key, label]) => (
                    <option key={key} value={key}>
                      {label}
                    </option>
                  ))}
                </select>
              </>
            )}

            {/* 快捷日期筛选浮层 */}
            <div className="tc-date-popover-wrap" ref={dateMenuRef}>
              <button
                type="button"
                className={`wbx-btn wbx-btn--sm${from || to ? ' is-filter-active' : ''}`}
                aria-expanded={dateMenuOpen}
                onClick={() => setDateMenuOpen(prev => !prev)}
              >
                <Calendar size={13} aria-hidden="true" />
                <span>{from || to ? `${from || '起'} ~ ${to || '今'}` : '日期筛选'}</span>
              </button>
              {dateMenuOpen && (
                <div className="tc-date-popover" role="dialog" aria-label="按创建日期筛选">
                  <div className="tc-date-presets">
                    {(
                      [
                        ['today', '今天'],
                        ['7d', '近 7 天'],
                        ['month', '本月'],
                      ] as [TaskDatePreset, string][]
                    ).map(([preset, label]) => (
                      <button
                        key={preset}
                        type="button"
                        className="wbx-btn wbx-btn--sm"
                        onClick={() => {
                          const range = computeDatePresetRange(preset, nowMs);
                          setFrom(range.from);
                          setTo(range.to);
                          reset();
                          setDateMenuOpen(false);
                        }}
                      >
                        {label}
                      </button>
                    ))}
                    {(from || to) && (
                      <button
                        type="button"
                        className="wb-link"
                        onClick={() => {
                          setFrom('');
                          setTo('');
                          reset();
                          setDateMenuOpen(false);
                        }}
                      >
                        清除
                      </button>
                    )}
                  </div>
                  <div className="tc-date-custom-row">
                    <div className="tc-filter-date-item">
                      <span>从</span>
                      <WorkbenchDatePicker
                        ariaLabel="创建日期从"
                        value={from}
                        rangeRole="start"
                        rangeStart={from}
                        rangeEnd={to}
                        allowClear
                        align="right"
                        onChange={v => {
                          setFrom(v);
                          reset();
                        }}
                      />
                    </div>
                    <div className="tc-filter-date-item">
                      <span>至</span>
                      <WorkbenchDatePicker
                        ariaLabel="创建日期至"
                        value={to}
                        rangeRole="end"
                        rangeStart={from}
                        rangeEnd={to}
                        allowClear
                        align="right"
                        onChange={v => {
                          setTo(v);
                          reset();
                        }}
                      />
                    </div>
                  </div>
                </div>
              )}
            </div>

            <select
              className="wb-select wbx-tc-select"
              aria-label="排序方式"
              value={sortKey}
              onChange={e => setSortKey(e.target.value as TaskCenterSortKey)}
            >
              <option value="created_desc">按创建时间</option>
              <option value="elapsed_desc">按耗时从长到短</option>
              <option value="files_desc">按产出文件数</option>
            </select>
          </div>
        </div>

        {archived && <p className="tc-info">已移出的任务仍保留文件和处理记录，恢复后所有同事同步可见。</p>}
        {pollError && (
          <p role="status" className="wb-notice">
            {pollError}现有记录保留。
          </p>
        )}
        {error && (
          <p role="alert" className="wb-error">
            {error}
          </p>
        )}
        {!!selected.length && (
          <div className="tc-batchbar">
            <strong className="tabular-nums">已选 {batchSummary.total} 项</strong>
            <button
              type="button"
              className="wbx-btn wbx-btn--sm wbx-btn--primary"
              disabled={busy || batchSummary.downloadableCount === 0}
              title={
                batchSummary.downloadableCount === 0
                  ? '所选任务暂无可打包下载的结果文件'
                  : `打包下载 ${batchSummary.downloadableCount} 项可用任务（自动跳过无文件或审批类任务）`
              }
              onClick={() =>
                void act(async () => {
                  const targets = chosen.filter(r => batchSummary.downloadableIds.includes(r.id));
                  const response = await request(`${API}/bundle`, { ids: batchSummary.downloadableIds });
                  saveDownloadBlob(await readDownloadResponse(response, '批量任务结果.zip'), '批量任务结果.zip');
                  pushToast(`已发起 ${targets.length} 项任务的批量文件保存。`);
                })
              }
            >
              <Download size={13.5} />
              <span>
                批量下载{batchSummary.downloadableCount > 0 ? ` (${batchSummary.downloadableCount})` : ''}
              </span>
            </button>
            {batchSummary.skippedDownloadCount > 0 && batchSummary.downloadableCount > 0 && (
              <span className="tc-batchbar__hint tabular-nums">
                自动跳过 {batchSummary.skippedDownloadCount} 项不可下载
              </span>
            )}
            {!archived && batchSummary.activeCount > 0 && (
              <button
                type="button"
                className="wbx-btn wbx-btn--sm wbx-btn--danger"
                disabled={busy}
                onClick={() => batchStopTasks(batchSummary.activeIds)}
              >
                <Square size={11.5} aria-hidden="true" />
                <span>批量停止 ({batchSummary.activeCount})</span>
              </button>
            )}
            <button
              type="button"
              className="wbx-btn wbx-btn--sm"
              disabled={busy || !chosen.length}
              onClick={() => setConfirm(chosen)}
            >
              {archived ? '恢复显示' : '移出列表'}
            </button>
            <button
              type="button"
              className="wbx-btn wbx-btn--sm wbx-btn--danger"
              disabled={busy || !deletableChosen.length}
              title={
                deletableChosen.length
                  ? `彻底删除 ${deletableChosen.length} 项已结束任务`
                  : '所选任务正在进行中，请先停止后再彻底删除'
              }
              onClick={() => openPermanentDelete(chosen)}
            >
              <Trash2 size={13} aria-hidden="true" />
              <span>彻底删除{deletableChosen.length ? ` (${deletableChosen.length})` : ''}</span>
            </button>
            <button type="button" className="wb-link" onClick={() => setSelected([])}>
              取消选择
            </button>
          </div>
        )}

        {/* 3. 单行紧凑 44px 任务列表（仅状态列保留语义色，两级字重，纯文字操作列） */}
        <div className="wbx-table-scroll wbx-taskcenter__scroll">
          <table className="wbx-table tc-table wbx-taskcenter__table">
            <thead>
              <tr>
                <th className="tc-col-check">
                  <input
                    type="checkbox"
                    aria-label="选择当前页任务"
                    checked={effectiveRecords.length > 0 && effectiveRecords.every(r => selected.includes(r.id))}
                    onChange={e => setSelected(e.target.checked ? effectiveRecords.map(r => r.id) : [])}
                  />
                </th>
                <th className="tc-col-task">任务内容</th>
                <th className="tc-col-source">来源 / 类型</th>
                <th className="tc-col-city">覆盖范围</th>
                <th className="tc-col-period">业务周期</th>
                <th className="tc-col-progress">状态与进度</th>
                <th className="tc-col-time">创建时间</th>
                <th className="tc-col-ops">操作</th>
              </tr>
            </thead>
            <tbody>
              {effectiveRecords.map(r => {
                const pName = platform(r);
                const kLabel = kindLabel(r.kind);
                const contentDisplay = formatTaskContentDisplay(r, {
                  datasetLabel,
                  platformName: pName,
                  kindLabel: kLabel,
                });
                const cleanTitle = contentDisplay.short;
                const diagNote = computeTaskDiagnosticNote(r);
                const citiesMeta = formatCitiesCompact(r.cities, r.datasets);
                const periodMeta = formatPeriodCompact(r.start, r.end, r.datasets, r.kind);
                const createdMeta = formatCompactTimestamp(r.created_at, nowMs);
                const guidance = taskGuidance(context(r));
                const isActive = ACTIVE.has(r.status);
                const canDelete = canPermanentlyDeleteTask(r);
                const progressMeta = computeTaskProgressMeta(r);
                const showProgressBar =
                  progressMeta.isActive &&
                  progressMeta.hasTotal &&
                  r.status !== 'queued' &&
                  (progressMeta.pct ?? 0) > 0;
                const isPausedProgress = ['waiting_login', 'waiting_manual'].includes(r.status);
                const elapsedSec = computeTaskElapsedSeconds(r, nowMs, syncMs);
                const elapsedText = formatTaskDuration(elapsedSec);
                const primaryAction = resolveTaskPrimaryAction(r, archived);
                const showDirBtn = canOpenTaskResultDirectory(r, archived);
                const isDetailOpen = activeFocused?.id === r.id;
                const pTone = platformTone(pName);
                const resolvedTone = taskTone(r.status);
                const popoverTone = (['active', 'waiting', 'success', 'error', 'muted'].includes(resolvedTone)
                  ? resolvedTone
                  : 'muted') as 'active' | 'waiting' | 'success' | 'error' | 'muted';
                const getPopoverModel = () =>
                  buildTaskProgressPopoverData(r, {
                    statusLabel: guidance.label,
                    tone: popoverTone,
                    percent: showProgressBar ? progressMeta.pct : null,
                    elapsedText,
                    platformName: pName,
                    diagNote,
                    nowMs,
                  });

                return (
                  <tr
                    key={r.id}
                    data-task-row-id={r.id}
                    data-task-ids={(r.member_ids && r.member_ids.length ? r.member_ids : [r.id]).join(' ')}
                    className={`tc-row${isDetailOpen ? ' is-detail-open' : ''}${pulsingTaskId === r.id ? ' is-newly-created' : ''}`}
                    onClick={() => openDetail(r)}
                  >
                    <td className="tc-col-check">
                      <input
                        type="checkbox"
                        aria-label={`选择${cleanTitle}`}
                        checked={selected.includes(r.id)}
                        onClick={e => e.stopPropagation()}
                        onChange={e =>
                          setSelected(v => (e.target.checked ? [...v, r.id] : v.filter(id => id !== r.id)))
                        }
                      />
                    </td>

                    {/* 任务内容：规范化单行展示，悬停与详情保留完整信息 */}
                    <td className="tc-col-task">
                      <span
                        className="tc-task-title"
                        title={diagNote ? `${contentDisplay.full} — ${diagNote.text}` : contentDisplay.full}
                      >
                        {cleanTitle}
                      </span>
                    </td>

                    {/* 来源 / 类型：单行统一深灰黑字 */}
                    <td className="tc-col-source">
                      <span className={`tc-platform-text is-${pTone}`}>{pName}</span>
                      <span className="tc-source-sep" aria-hidden="true">·</span>
                      <span className="tc-kind-text">{kLabel}</span>
                    </td>

                    {/* 覆盖范围：精简整齐对齐 */}
                    <td className="tc-col-city">
                      <span className="tc-city-inline" title={citiesMeta.full}>
                        {citiesMeta.short}
                      </span>
                    </td>

                    {/* 业务周期：等宽对齐 */}
                    <td className="tc-col-period">
                      <span className="tc-period-inline tabular-nums" title={periodMeta.full}>
                        {periodMeta.short}
                      </span>
                    </td>

                    {/* 状态与进度：唯一保留语义色的列，悬停进度胶囊浮窗展示耗时与处理节点 */}
                    <td className="tc-col-progress">
                      <div className="tc-progress-top">
                        <StatusHoverPopover getModel={getPopoverModel} badgeLabel={guidance.label}>
                          <span
                            className={`wbx-pill ${toneClass(resolvedTone)}${showProgressBar ? ' wbx-pill--has-progress' : ''}${isPausedProgress ? ' is-paused' : ''}`}
                            aria-label={showProgressBar ? `${guidance.label} ${progressMeta.pct}%` : guidance.label}
                          >
                            {showProgressBar && (
                              <span
                                className="wbx-pill__fill"
                                style={{ width: `${Math.max(0, Math.min(100, progressMeta.pct ?? 0))}%` }}
                                aria-hidden="true"
                              />
                            )}
                            <span className="wbx-pill__content">
                              <span className="wbx-pill__lead">
                                {isActive && !['stopping', 'cancelling', 'waiting_login', 'waiting_manual', 'queued'].includes(r.status) ? (
                                  <Loader2 size={11.5} className="animate-spin wbx-pill__icon" aria-hidden="true" />
                                ) : (
                                  <span className="wbx-pill__dot" aria-hidden="true" />
                                )}
                                <span className="wbx-pill__label">{guidance.label}</span>
                              </span>
                              {showProgressBar && (
                                <span className="wbx-pill__pct tabular-nums">{progressMeta.pct}%</span>
                              )}
                            </span>
                          </span>
                        </StatusHoverPopover>
                      </div>
                    </td>

                    {/* 创建时间 */}
                    <td className="tc-col-time tabular-nums" title={createdMeta.full}>
                      {(() => {
                        const [dayPart, clockPart] = createdMeta.short.split(' ');
                        return clockPart ? (
                          <span className="tc-time-pair">
                            <span>{dayPart}</span>
                            <span>{clockPart}</span>
                          </span>
                        ) : (
                          createdMeta.short
                        );
                      })()}
                    </td>

                    {/* 4 轨定宽操作网格：[自适应辅助图标] [74px 主操作] [9px 分割线] [26px 移出] */}
                    <td className="tc-col-ops">
                      <div
                        className={`tc-row-ops${archived ? ' is-archived' : ''}`}
                        onClick={e => e.stopPropagation()}
                      >
                        {!archived && (
                          <div className="tc-aux-group tc-op-slot-aux">
                            {primaryAction?.type === 'attention' && isActive && (
                              <button
                                type="button"
                                className="tc-icon-btn tc-stop-icon-btn"
                                title={
                                  ['stopping', 'cancelling'].includes(r.status)
                                    ? '停止中'
                                    : r.status === 'queued'
                                      ? '取消排队'
                                      : '停止任务'
                                }
                                aria-label={`${r.status === 'queued' ? '取消排队' : '停止'} ${cleanTitle}`}
                                disabled={busy || ['stopping', 'cancelling'].includes(r.status)}
                                onClick={() => stopTask(r)}
                              >
                                <Square size={9} fill="currentColor" strokeWidth={1.8} aria-hidden="true" />
                              </button>
                            )}
                            {primaryAction?.type === 'attention' && !isActive && r.available_files > 0 && (
                              <button
                                type="button"
                                className="tc-icon-btn"
                                title={`先下载已生成的 ${r.available_files} 个文件`}
                                aria-label={`下载 ${cleanTitle} 已有文件`}
                                disabled={busy}
                                onClick={() => downloadResult(r)}
                              >
                                <Download size={13.5} aria-hidden="true" />
                              </button>
                            )}
                            {showDirBtn && (
                              <button
                                type="button"
                                className="tc-icon-btn"
                                title="打开本地结果目录"
                                aria-label={`打开 ${cleanTitle} 本地结果目录`}
                                disabled={busy}
                                onClick={() => void showDirectory(r)}
                              >
                                <FolderOpen size={13.5} aria-hidden="true" />
                              </button>
                            )}
                          </div>
                        )}

                        {primaryAction?.type === 'restore' && (
                          <button
                            type="button"
                            className="tc-op-cta is-primary tc-op-slot-main"
                            disabled={busy}
                            onClick={() => setConfirm([r])}
                          >
                            <span>恢复</span>
                          </button>
                        )}

                        {primaryAction?.type === 'download' && (
                          <button
                            type="button"
                            className="tc-op-cta is-primary tc-op-slot-main"
                            disabled={busy}
                            title={r.available_files > 1 ? `打包下载全部 ${r.available_files} 个文件` : '下载结果文件'}
                            onClick={() => downloadResult(r)}
                          >
                            <span>下载</span>
                          </button>
                        )}

                        {primaryAction?.type === 'price' && (
                          <button
                            type="button"
                            className="tc-op-cta is-primary tc-op-slot-main"
                            onClick={() => openPrice(r)}
                          >
                            <span>{primaryAction.label}</span>
                          </button>
                        )}

                        {primaryAction?.type === 'attention' && (
                          <button
                            type="button"
                            className={`tc-op-cta is-${primaryAction.tone} tc-op-slot-main`}
                            onClick={() => (r.price_id ? openPrice(r) : openDetail(r, 'history'))}
                          >
                            <span>{primaryAction.label}</span>
                          </button>
                        )}

                        {!archived && isActive && !primaryAction && (
                          <button
                            type="button"
                            className="tc-stop-btn tc-op-slot-main"
                            title={
                              ['stopping', 'cancelling'].includes(r.status)
                                ? '停止中'
                                : r.status === 'queued'
                                  ? '取消排队'
                                  : '停止任务'
                            }
                            aria-label={`${r.status === 'queued' ? '取消排队' : '停止'} ${cleanTitle}`}
                            disabled={busy || ['stopping', 'cancelling'].includes(r.status)}
                            onClick={() => stopTask(r)}
                          >
                            <span>
                              {['stopping', 'cancelling'].includes(r.status)
                                ? '停止中'
                                : r.status === 'queued'
                                  ? '取消'
                                  : '停止'}
                            </span>
                          </button>
                        )}

                        {!archived && !isActive && !primaryAction && (
                          <button
                            type="button"
                            className="tc-op-cta is-neutral tc-op-slot-main"
                            onClick={() => openDetail(r, 'history')}
                          >
                            <span>查看详情</span>
                          </button>
                        )}

                        {archived ? (
                          <>
                            <span className="tc-op-sep tc-op-slot-sep" aria-hidden="true" />
                            <button
                              type="button"
                              className="tc-icon-btn tc-delete-btn tc-op-slot-remove"
                              title={canDelete ? '彻底删除' : '进行中任务请先停止后再彻底删除'}
                              aria-label={`彻底删除 ${cleanTitle}`}
                              disabled={busy || !canDelete}
                              onClick={() => openPermanentDelete([r])}
                            >
                              <Trash2 size={13.5} aria-hidden="true" />
                            </button>
                          </>
                        ) : (
                          <>
                            <span className="tc-op-sep tc-op-slot-sep" aria-hidden="true" />
                            <button
                              type="button"
                              className="tc-icon-btn tc-remove-btn tc-op-slot-remove"
                              title={isActive ? '停止并移出列表' : '移出列表'}
                              aria-label={`${isActive ? '停止并移出' : '移出'} ${cleanTitle}`}
                              disabled={busy}
                              onClick={() => setConfirm([r])}
                            >
                              <X size={13.5} aria-hidden="true" />
                            </button>
                          </>
                        )}
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>

        {!effectiveRecords.length &&
          (loading ? (
            <div className="wbx-taskcenter__skeleton">
              <SkeletonRows rows={5} columns={7} label="任务列表加载中" />
            </div>
          ) : (
            <EmptyState
              icon={Inbox}
              title={pollError ? '正在连接后台服务' : archived ? '暂无已移出的归档任务' : '当前条件下暂无匹配任务'}
              description={
                pollError
                  ? '正在同步最新任务记录，请稍候自动刷新或手动点击刷新。'
                  : archived
                    ? '被移出列表的历史任务会保存在此处，文件与处理记录均完整保留。'
                    : search || status || system || kind || from || to
                      ? '可尝试清空搜索词或筛选条件，恢复查看全部采集、报表与核算任务。'
                      : '在「新建采集」或「薪资核算」提交任务后，可在此实时追踪进度并一键领取结果文件。'
              }
              actions={
                search || status || system || kind || from || to
                  ? [
                      {
                        label: '重置筛选条件',
                        tone: 'primary',
                        icon: RotateCcw,
                        onClick: () => {
                          setSearch('');
                          setQuery('');
                          setStatus('');
                          setSystem('');
                          setKind('');
                          setFrom('');
                          setTo('');
                          reset();
                        },
                      },
                    ]
                  : [
                      {
                        label: '刷新任务列表',
                        tone: 'secondary',
                        icon: RefreshCw,
                        onClick: () => setVersion(v => v + 1),
                      },
                    ]
              }
            />
          ))}

        <footer className="tc-pagination" aria-label="任务中心分页">
          <div className="tc-pagination__meta tabular-nums">
            <span>
              共 {effectiveTotal} 条 · 当前第{' '}
              {effectiveTotal === 0 ? 0 : (effectivePage - 1) * pageSize + 1}-
              {Math.min(effectivePage * pageSize, effectiveTotal)} 条
            </span>
            <label className="tc-pagination__size">
              <span>每页</span>
              <select
                className="wb-select"
                aria-label="任务中心每页条数"
                value={pageSize}
                onChange={e => {
                  setPageSize(Number(e.target.value));
                  setPage(1);
                  setSelected([]);
                }}
              >
                <option value={10}>10 条</option>
                <option value={20}>20 条</option>
                <option value={50}>50 条</option>
              </select>
            </label>
          </div>
          <div className="tc-pagination__controls">
            <button
              type="button"
              className="wbx-btn wbx-btn--sm"
              disabled={effectivePage <= 1 || loading}
              onClick={() => {
                setPage(p => p - 1);
                setSelected([]);
              }}
            >
              上一页
            </button>
            <span className="tabular-nums tc-pagination__indicator">
              第 {effectivePage} / {effectivePages} 页
            </span>
            <button
              type="button"
              className="wbx-btn wbx-btn--sm"
              disabled={effectivePage >= effectivePages || loading}
              onClick={() => {
                setPage(p => p + 1);
                setSelected([]);
              }}
            >
              下一页
            </button>
          </div>
        </footer>

        <TaskDetailDrawer
          task={activeFocused}
          tasks={effectiveRecords}
          initialTab={detailTab}
          archived={archived}
          busy={busy}
          nowMs={nowMs}
          syncMs={syncMs}
          selectedRunId={selectedRunId}
          execution={execution}
          reviewSummary={reviewSummary}
          error={error}
          platformName={platform}
          kindLabel={kindLabel}
          rawTitle={rawTitle}
          onClose={() => setFocused(null)}
          onSelectTask={next => {
            setFocused(next);
            if (next.action_run_id) onOpenAttempt(next.action_run_id);
          }}
          onDownloadResult={downloadResult}
          onDownloadFile={(r, file) => void download(r, file)}
          onDownloadSources={r => void download(r, undefined, true)}
          onShowDirectory={r => void showDirectory(r, 'result')}
          onShowManifestDirectory={r => void showDirectory(r, 'manifest')}
          onStopTask={stopTask}
          onArchiveOrRestore={r => setConfirm([r])}
          onPermanentDelete={r => openPermanentDelete([r])}
          onRetryTask={handleRetryTask}
          onOpenAuth={authSys => handleOpenAuth(authSys)}
          onNavigatePayroll={onNavigatePayroll}
          onOpenPrice={onOpenPrice ? openPrice : undefined}
          onNavigateGenerate={onNavigateGenerate}
          onOpenAttempt={onOpenAttempt}
          onReloadExecution={r => openDetail(r, 'history')}
        />

        {confirm && (
          <WorkbenchConfirmModal
            title={archived ? '恢复任务显示' : '移出任务列表'}
            description={`将${archived ? '恢复' : '移出'} ${confirm.length} 个任务，对共享工作台所有同事生效。`}
            hint={`进行中的任务确认停止后移出。文件、处理记录和业务资料均保留。${archived ? '' : '之后可在「已移出」中恢复。'}`}
            items={confirm.map(r => `${cleanTaskTitle(rawTitle(r), platform(r), kindLabel(r.kind))} · ${r.id.slice(-6).toUpperCase()}`)}
            confirmLabel={archived ? '确认恢复' : '确认移出，保留文件'}
            confirmTone={archived ? 'primary' : 'danger'}
            busy={busy}
            error={error}
            onCancel={() => setConfirm(null)}
            onConfirm={() => void changeVisibility(confirm)}
          />
        )}

        {deleteTargets && (
          <WorkbenchConfirmModal
            title="彻底删除任务"
            description={`将永久删除 ${deleteTargets.length} 个任务的数据库记录，此操作不可撤销，且无法从「已移出」恢复。`}
            hint="进行中或排队中的任务需先停止后才能彻底删除。"
            items={deleteTargets.map(r => {
              const display = formatTaskContentDisplay(r, {
                datasetLabel,
                platformName: platform(r),
                kindLabel: kindLabel(r.kind),
              });
              return `${display.short} · ${r.id.slice(-6).toUpperCase()}`;
            })}
            extraContent={
              <label className="wbx-modal__check">
                <input
                  type="checkbox"
                  checked={deleteFiles}
                  disabled={busy}
                  onChange={e => setDeleteFiles(e.target.checked)}
                />
                <span>同时清理该任务的本地结果目录与产出文件（取消勾选仅删除记录，保留本地文件）</span>
              </label>
            }
            confirmLabel="确认彻底删除"
            confirmTone="danger"
            busy={busy}
            error={error}
            onCancel={() => setDeleteTargets(null)}
            onConfirm={() => void permanentDelete(deleteTargets)}
          />
        )}

        <WorkbenchToast toast={toast} onDismiss={() => setToast(null)} />
      </section>
    </div>
  );
}

