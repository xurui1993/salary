import React, { Suspense, lazy, useState, useEffect, useLayoutEffect, useRef } from "react";
import {createUploadArchive} from './lib/uploadArchive';
import { uploadSource } from "./lib/uploadSource";
import { readDownloadResponse, saveDownloadBlob } from "./lib/outputDownload";
import {pendingQueueSubmission,prepareQueueSubmission,sendQueueSubmission} from './lib/payrollQueueSubmit';
import {planPayrollUpload} from './lib/payrollUploadPlan';
import { THEMES } from "./constants";
import { LogEntry, AppConfig } from "./types";
import { FengshenLoginModal, FengshenAuthStatus } from "./components/FengshenLoginModal";
import { requestFengshenAuth } from "./lib/fengshenAuthApi";
import type { TaskItem } from "./components/CorePage";
import {
  X,
  Menu,
  SlidersHorizontal,
  Calculator,
  FileSpreadsheet,
  FolderCheck,
  Layers,
  UsersRound,
  Radar,
  Search,
} from "lucide-react";
import { UploadProgressOverlay } from "./components/UploadProgressOverlay";
import type { PayrollPreparationState } from './components/PayrollPreparation';
import type { RunResult } from './components/RunResultCard';
import { restorePayrollSourceMode } from './payrollSource';
import { FengshenDownloadCenter } from "./components/FengshenDownloadCenter";
import { getWorkspaceId } from "./utils";
import { WorkbenchDrawer } from "./components/WorkbenchDrawer";
import { fetchWithPreflight } from "./lib/authPreflight";
import { TaskStatusNotifier } from "./components/TaskStatusNotifier";
import { BaizeAuthModal } from "./components/BaizeAuthModal";
import {useStationDirectory,stationCountText} from './lib/useStationDirectory';
import { initialTaskKind, TASK_KIND_LABELS, type TaskKind } from "./lib/taskCatalog";
import {
  COLLECTION_SUB_VIEWS,
  getPayrollSidebarBadge,
  type PayrollSubView,
  type PlatformStatusMap,
} from "./lib/workbench";
import { DOWNLOAD_PLATFORMS,type DownloadPlatform } from './lib/downloadModules';
import { PlatformDock } from './components/PlatformDock';
import { LighthousePenaltyQueryPanel } from './components/LighthousePenaltyQueryPanel';
import { DualRailSidebar } from './components/DualRailSidebar';
import { HeaderBreadcrumb } from './components/HeaderBreadcrumb';
import {
  buildShellCommands,
  getBreadcrumbModel,
  LIGHTHOUSE_QUERY_SUBMODULES,
  SPECIAL_REPORT_SUBMODULES,
  type ShellCommandAction,
  type ShellCommandItem,
} from './lib/shellNav';
import { APP_TITLE } from './lib/appMeta';
import { BP, currentViewportWidth } from './lib/breakpoints';
import {
  syncGlobalPlatformAuth,
} from './lib/demoMode';
import {
  buildTaskReturnTarget,
  computeTaskHeaderCounts,
  detectTaskNotifications,
  filterSuppressedTaskAlerts,
  isFengshenExportAuthActive,
  readAutoJumpPreference,
  writeAutoJumpPreference,
  type TaskNotificationRecord,
  type TaskReturnTarget,
  type TaskStatusAlert,
} from './lib/taskWorkflow';
import { arePlatformStatusMapsEqual } from './lib/perfUtils';
import { AuthLoadingSplash, AuthPortal } from './components/AuthPortal';

const CorePage = lazy(() => import('./components/CorePage').then(m => ({ default: m.CorePage })));
const FulltimePayrollWorkbench = lazy(() => import('./components/FulltimePayrollWorkbench').then(m => ({ default: m.FulltimePayrollWorkbench })));
const FilePickup = lazy(() => import('./components/FilePickup').then(m => ({ default: m.FilePickup })));
const StationDeductionManager = lazy(() => import('./components/StationDeductionManager').then(m => ({ default: m.StationDeductionManager })));
const SystemTemplatesPanel = lazy(() => import('./components/SystemTemplatesPanel').then(m => ({ default: m.SystemTemplatesPanel })));
const OverdueReviewPanel = lazy(() => import('./components/OverdueReviewPanel').then(m => ({ default: m.OverdueReviewPanel })));
const PriceTaskPanel = lazy(() => import('./components/PriceTaskPanel').then(m => ({ default: m.PriceTaskPanel })));
const PriceArchivePanel = lazy(() => import('./components/PriceArchivePanel').then(m => ({ default: m.PriceArchivePanel })));
const RiderArchiveQueryPanel = lazy(() => import('./components/RiderArchiveQueryPanel').then(m => ({ default: m.RiderArchiveQueryPanel })));
const AccountManagementPage = lazy(() => import('./components/AccountManagementPage').then(m => ({ default: m.AccountManagementPage })));
const NoModuleAccessNotice = lazy(() => import('./components/AccountManagementPage').then(m => ({ default: m.NoModuleAccessNotice })));
const PlatformAuthCenterPage = lazy(() => import('./components/PlatformAuthCenterPage').then(m => ({ default: m.PlatformAuthCenterPage })));
const ScheduledTasksPage = lazy(() => import('./components/ScheduledTasksPage').then(m => ({ default: m.ScheduledTasksPage })));
const CommandPaletteModal = lazy(() => import('./components/CommandPaletteModal').then(m => ({ default: m.CommandPaletteModal })));
const TerminalPanel = lazy(() => import('./components/TerminalPanel').then(m => ({ default: m.TerminalPanel })));
import {
  DEFAULT_DISPLAY_CONFIG,
  applyDisplayAdaptationToDocument,
  detectScreenEnvironment,
} from './lib/displayAdaptation';
import { HeaderAccountBar, WorkspaceInspectBanner } from './components/HeaderAccountBar';
import { HeaderThemeSwitcher } from './components/HeaderThemeSwitcher';
import {
  useWorkbenchTheme,
  type ResolvedTheme,
  type ThemePreference,
} from './lib/theme';
import {
  fetchWorkspaceSession,
  hasModulePermission,
  loginWorkspaceAccount,
  logoutWorkspaceAccount,
  switchInspectWorkspace,
  switchToHostAdmin,
  syncStoredWorkspaceId,
  type WorkspaceSessionState,
} from './lib/workspaceAuth';
import {
  getGlobalWorkbenchConfig,
  isBusinessModuleEnabled,
  setGlobalWorkbenchConfig,
  useGlobalWorkbenchConfig,
} from './lib/workbenchConfig';

const EMPTY_SHELL_COMMANDS: ShellCommandItem[] = [];

const KeepAliveStage = React.memo(
  function KeepAliveStage({
    active,
    watchKey,
    children,
  }: {
    active: boolean;
    watchKey?: string | number;
    children: React.ReactNode;
  }) {
    return <>{children}</>;
  },
  (prev, next) => !prev.active && !next.active && prev.watchKey === next.watchKey,
);

export default function App() {
  const {
    preference: themePreference,
    resolvedTheme,
    setPreference: setThemePreference,
  } = useWorkbenchTheme();
  const [session, setSession] = useState<WorkspaceSessionState | null>(null);
  const [loadingSession, setLoadingSession] = useState(true);
  const [sessionBootError, setSessionBootError] = useState(false);

  const refreshSession = async (isInitialBoot = false) => {
    try {
      const next = await fetchWorkspaceSession();
      if (next?.global_config) {
        const cur = getGlobalWorkbenchConfig();
        if (next.global_config.version !== cur.version || next.global_config.updated_at !== cur.updated_at) {
          setGlobalWorkbenchConfig(next.global_config);
        }
      }
      setSessionBootError(false);
      setSession(next);
      setLoadingSession(false);
    } catch {
      if (isInitialBoot) {
        setSessionBootError(true);
      }
      setLoadingSession(false);
    }
  };

  useEffect(() => {
    void refreshSession(true);
  }, []);

  // Automatically recover if backend was still warming up on first load
  useEffect(() => {
    if (!sessionBootError || session) return;
    const timer = setTimeout(() => {
      void refreshSession(true);
    }, 1800);
    return () => clearTimeout(timer);
  }, [sessionBootError, session]);

  useEffect(() => {
    if (!session?.global_config) return;
    const cur = getGlobalWorkbenchConfig();
    if (
      session.global_config.version !== cur.version ||
      session.global_config.updated_at !== cur.updated_at
    ) {
      setGlobalWorkbenchConfig(session.global_config);
    }
  }, [session?.global_config]);

  // Poll session lightly so LAN members receive global config and account changes
  useEffect(() => {
    if (!session?.authenticated) return;
    const timer = setInterval(() => {
      if (document.visibilityState === 'visible') {
        void refreshSession();
      }
    }, 25000);
    return () => clearInterval(timer);
  }, [session?.authenticated]);

  if ((loadingSession || sessionBootError) && !session) {
    return <AuthLoadingSplash />;
  }

  if (!session || !session.authenticated || !session.user) {
    return (
      <AuthPortal
        session={
          session || {
            initialized: true,
            authenticated: false,
            host_machine: false,
            local_loopback: false,
            host_auto_login: false,
            can_switch_to_host: false,
            bootstrap_allowed: false,
            user: null,
            permission_keys: [],
            permission_labels: {} as any,
            workspaces: [],
          }
        }
        onAuthenticated={next => {
          try {
            sessionStorage.removeItem('wb_platform_auth_cache_v1');
            sessionStorage.removeItem('payroll_queue_focus_id');
          } catch {}
          if (next?.global_config) {
            setGlobalWorkbenchConfig(next.global_config);
          }
          setSession(next);
        }}
        onRefreshSession={refreshSession}
      />
    );
  }

  return (
    <AuthenticatedWorkbench
      key={`${session.user.id}:${session.user.effective_workspace}`}
      session={session}
      onSessionUpdate={setSession}
      onRefreshSession={refreshSession}
      themePreference={themePreference}
      resolvedTheme={resolvedTheme}
      onSelectTheme={setThemePreference}
    />
  );
}

function AuthenticatedWorkbench({
  session,
  onSessionUpdate,
  onRefreshSession,
  themePreference,
  resolvedTheme,
  onSelectTheme,
}: {
  session: WorkspaceSessionState;
  onSessionUpdate: React.Dispatch<React.SetStateAction<WorkspaceSessionState | null>>;
  onRefreshSession: () => Promise<void>;
  themePreference: ThemePreference;
  resolvedTheme: ResolvedTheme;
  onSelectTheme: (next: ThemePreference) => void;
}) {
  const currentUser = session.user!;
  const globalConfig = useGlobalWorkbenchConfig();
  const isAdmin = currentUser.role === 'admin';
  const theme = THEMES[0];

  const [missingCityTeams, setMissingCityTeams] = useState<string[]>([]);
  const [missingCityMap, setMissingCityMap] = useState<Record<string, string>>({});
  const [missingCityUuid, setMissingCityUuid] = useState<string | null>(null);
  
  const handleSaveMissingCities = async () => {
    try {
      const res1 = await fetch("/api/update_config_cities", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mapping: missingCityMap }),
      });
      const data1 = await res1.json();
      if (!data1.success) {
        throw new Error(data1.error || "保存失败");
      }
      
      if (missingCityUuid) {
        const res2 = await fetch("/api/resume_task", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ uuid: missingCityUuid, action: true }),
        });
        const data2 = await res2.json();
        if (data2.error) {
          throw new Error(data2.error);
        }
      }
      
      setMissingCityTeams([]);
      setMissingCityMap({});
      setMissingCityUuid(null);
      showToast("映射保存成功，任务继续执行...", "success");
    } catch (e) {
      showToast("保存失败: " + String(e), "error");
    }
  };

  const handleCancelMissingCities = async () => {
    try {
      if (missingCityUuid) {
        await fetch("/api/resume_task", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ uuid: missingCityUuid, action: false }),
        });
      }
      setMissingCityTeams([]);
      setMissingCityMap({});
      setMissingCityUuid(null);
      showToast("任务已取消", "info");
    } catch (e) {
      showToast("取消失败: " + String(e), "error");
    }
  };

  const appTheme = 'light' as const;

  useEffect(() => {
    document.title = APP_TITLE;
  }, []);

  const workspaceId = currentUser.effective_workspace || 'download_shared';
  useEffect(() => {
    syncStoredWorkspaceId(workspaceId);
  }, [workspaceId]);

  const fetchWithAuth = async (url: string, options: RequestInit = {}) => {
    const headers = new Headers(options.headers || {});
    headers.set("x-workspace-id", encodeURIComponent(workspaceId));
    if (currentUser.inspecting) {
      headers.set("x-inspect-workspace", encodeURIComponent(workspaceId));
    }
    const response = await fetchWithPreflight(
      url,
      { ...options, credentials: "same-origin", headers },
      (requestUrl, requestOptions) => fetch(requestUrl, requestOptions),
    );
    if (response.status === 401) {
      void onRefreshSession();
    }
    return response;
  };

  const [activeMenu, setActiveMenu] = useState(new URLSearchParams(window.location.search).has('batch') ? 'core' : 'fengshen_downloads');
  const activeMenuRef = useRef(activeMenu);
  useEffect(() => {
    activeMenuRef.current = activeMenu;
  }, [activeMenu]);

  const quickPayrollInputRef = useRef<HTMLInputElement>(null);
  // 外壳断点状态（D6：只用 1280/1024/768 三档；纯函数来自 lib/breakpoints）
  const [viewportWidth, setViewportWidth] = useState<number>(() => currentViewportWidth());
  const [screenEnv, setScreenEnv] = useState(() => detectScreenEnvironment());
  const [mobileNavOpen, setMobileNavOpen] = useState(false);
  const [dockOpen, setDockOpen] = useState(false);
  const [cmdkOpen, setCmdkOpen] = useState(false);
  const [logDrawerOpen, setLogDrawerOpen] = useState(false);
  useEffect(() => {
    let frame = 0;
    const onResize = () => {
      if (frame) cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        setViewportWidth(currentViewportWidth());
        setScreenEnv(detectScreenEnvironment());
      });
    };
    window.addEventListener('resize', onResize);
    return () => {
      window.removeEventListener('resize', onResize);
      if (frame) cancelAnimationFrame(frame);
    };
  }, []);
  const isDrawerMode = viewportWidth <= BP.sm;
  const [sidebarIsCollapsed, setSidebarIsCollapsed] = useState<boolean>(() => {
    try {
      return localStorage.getItem('workbench_sidebar_collapsed') === '1';
    } catch {
      return false;
    }
  });
  const toggleSidebarCollapsed = () => {
    setSidebarIsCollapsed(prev => {
      const next = !prev;
      try {
        localStorage.setItem('workbench_sidebar_collapsed', next ? '1' : '0');
      } catch {}
      return next;
    });
  };
  useLayoutEffect(() => {
    applyDisplayAdaptationToDocument(DEFAULT_DISPLAY_CONFIG, screenEnv.detectedClass);
  }, [screenEnv.detectedClass]);
  useEffect(() => {
    if (!isDrawerMode) setMobileNavOpen(false);
  }, [isDrawerMode]);
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.isComposing) return;
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') {
        event.preventDefault();
        setCmdkOpen(prev => !prev);
        return;
      }
      if (event.metaKey || event.ctrlKey || event.altKey) return;
      const target = event.target as HTMLElement | null;
      const isEditable =
        !!target &&
        (target.tagName === 'INPUT' ||
          target.tagName === 'TEXTAREA' ||
          target.tagName === 'SELECT' ||
          target.isContentEditable);
      if (isEditable) return;
      if (event.key.toLowerCase() === 'l') {
        event.preventDefault();
        setLogDrawerOpen(prev => !prev);
      } else if (event.key === '[') {
        event.preventDefault();
        toggleSidebarCollapsed();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [isDrawerMode]);
  const [deductionDefaultOnly, setDeductionDefaultOnly] = useState(false);
  const [deductionVersion, setDeductionVersion] = useState(0);
  const [payrollSubView, setPayrollSubView] = useState<PayrollSubView>('batches');
  const [workspaceView, setWorkspaceView] = useState<
    | 'create'
    | 'history'
    | 'pickup'
    | 'accounts'
    | 'platform-auth'
    | 'scheduled-tasks'
  >('create');
  const [downloadPlatform,setDownloadPlatform]=useState<DownloadPlatform>(()=>{
    try{
      const saved=localStorage.getItem('workbench_download_platform');
      if (saved === 'baize' || saved === 'payout') return 'fengshen';
      if (saved === 'lanorange') return 'lanorange_mdr';
      return DOWNLOAD_PLATFORMS.find(value=>value.id===saved)?.id||'fengshen';
    }catch{return 'fengshen';}
  });
  const [activeReportId, setActiveReportId] = useState<string>(() => {
    try {
      const saved = localStorage.getItem('workbench_active_report_id');
      return (
        SPECIAL_REPORT_SUBMODULES.find(item => item.id === saved)?.id ||
        LIGHTHOUSE_QUERY_SUBMODULES.find(item => item.id === saved)?.id ||
        SPECIAL_REPORT_SUBMODULES[0].id
      );
    } catch {
      return SPECIAL_REPORT_SUBMODULES[0].id;
    }
  });
  const [historyAll,setHistoryAll]=useState(false);
  const platformMeta=DOWNLOAD_PLATFORMS.find(value=>value.id===downloadPlatform)!;
  const platformLabel=platformMeta.label;
  const platformNavLabel=platformMeta.navLabel;
  const canCollection =
    hasModulePermission(currentUser, 'collection') &&
    (isAdmin || isBusinessModuleEnabled('collection', globalConfig));
  const canReports =
    hasModulePermission(currentUser, 'reports') &&
    (isAdmin || isBusinessModuleEnabled('reports', globalConfig));
  const canPayroll =
    hasModulePermission(currentUser, 'payroll') &&
    (isAdmin || isBusinessModuleEnabled('payroll', globalConfig));
  const canManageSharedAuth = hasModulePermission(currentUser, 'shared_auth_manage');
  const [taskKind, setTaskKind] = useState<TaskKind>(() => {
    const initial = initialTaskKind();
    if (initial === 'payroll' && !canPayroll) {
      if (canCollection) return 'download';
      if (canReports) return 'generate';
    }
    if (initial === 'download' && !canCollection) {
      if (canReports) return 'generate';
      if (canPayroll) return 'payroll';
    }
    if (initial === 'generate' && !canReports) {
      if (canCollection) return 'download';
      if (canPayroll) return 'payroll';
    }
    return initial;
  });
  useEffect(() => {
    if (!canCollection && !canReports && !canPayroll && workspaceView === 'create') {
      setWorkspaceView('history');
    }
  }, [canCollection, canReports, canPayroll]);
  const [taskFormLocked, setTaskFormLocked] = useState(false);
  const preflightReturnViewRef = useRef<'create' | 'history' | 'pickup' | 'accounts' | 'scheduled-tasks'>('create');
  const [activeDownloadCount, setActiveDownloadCount] = useState(0);
  const [taskAttentionCount, setTaskAttentionCount] = useState(0);
  const [autoJumpTaskCenter, setAutoJumpTaskCenter] = useState<boolean>(() => readAutoJumpPreference());
  const [taskReturnTarget, setTaskReturnTarget] = useState<TaskReturnTarget | null>(null);
  const [taskHighlightId, setTaskHighlightId] = useState('');
  const [taskFocusRecordId, setTaskFocusRecordId] = useState('');
  const [taskAlerts, setTaskAlerts] = useState<TaskStatusAlert[]>([]);
  const [baizeAuthOpen, setBaizeAuthOpen] = useState(false);
  const taskSnapshotRef = useRef<Map<string, string> | null>(null);
  const taskHydratedAtRef = useRef<number | null>(null);
  const submittedTaskIdsRef = useRef<Map<string, number>>(new Map());
  const payrollQueueSnapshotRef = useRef<Map<string, string> | null>(null);
  const payrollHydratedAtRef = useRef<number | null>(null);
  const fengshenAuthStatusRef = useRef<FengshenAuthStatus | null>(null);
  const payrollFetchRef = useRef(fetchWithAuth);
  payrollFetchRef.current = fetchWithAuth;
  const seenTaskAlertKeysRef = useRef<Set<string>>(new Set());
  const [payrollResumeVersion, setPayrollResumeVersion] = useState(0);
  const mainScrollRef = useRef<HTMLElement | null>(null);
  const lastRouteSigRef = useRef('');
  const currentRouteSig = `${workspaceView}|${taskKind}|${downloadPlatform}|${activeReportId}|${payrollSubView}`;
  useLayoutEffect(() => {
    if (!lastRouteSigRef.current) {
      lastRouteSigRef.current = currentRouteSig;
      return;
    }
    if (lastRouteSigRef.current !== currentRouteSig) {
      lastRouteSigRef.current = currentRouteSig;
      if (mainScrollRef.current && mainScrollRef.current.scrollTop > 0) {
        mainScrollRef.current.scrollTop = 0;
      }
    }
  }, [currentRouteSig]);

  const handleToggleAutoJumpTaskCenter = (next: boolean) => {
    setAutoJumpTaskCenter(next);
    writeAutoJumpPreference(next);
  };
  useEffect(() => { try { localStorage.setItem('workbench_task_kind', taskKind); } catch {} setActiveMenu(taskKind === 'payroll' ? 'core' : 'fengshen_downloads'); }, [taskKind]);
  const navigateWorkspace = (
    view:
      | 'create'
      | 'history'
      | 'pickup'
      | 'accounts'
      | 'platform-auth'
      | 'scheduled-tasks',
  ) => {
    if (view === 'accounts' && !isAdmin) {
      showToast('仅系统管理员可访问该管理页面', 'error');
      return;
    }
    setWorkspaceView(view);
    if (view === 'create' || view === 'history') {
      setDownloadNavigation(previous =>
        previous.view === view && view === 'create'
          ? previous
          : { view, version: previous.version + 1 },
      );
    }
  };
  const triggerUrlDownload = (url: string) => {
    const link = document.createElement('a');
    link.href = url;
    link.download = '';
    link.rel = 'noopener';
    document.body.appendChild(link);
    link.click();
    link.remove();
  };
  const openDownloadModule=(platform:DownloadPlatform)=>{
    setDownloadPlatform(platform);try{localStorage.setItem('workbench_download_platform',platform);}catch{}
    setHistoryAll(false);setTaskKind('download');navigateWorkspace('create');
  };
  const openReportModule = (reportId: string) => {
    setActiveReportId(reportId);
    try { localStorage.setItem('workbench_active_report_id', reportId); } catch {}
    setHistoryAll(false);
    setTaskKind('generate');
    navigateWorkspace('create');
  };
  const [platformStatuses, setPlatformStatuses] = useState<PlatformStatusMap>({});
  const prevPlatformReadyRef = useRef<Record<string, boolean>>({});
  useEffect(() => {
    const PLATFORM_NAMES: Record<string, string> = {
      fengshen: '风神',
      lanorange_mdr: '新蓝橙',
      baize: '商翼',
      xiaoxiang: '小象灯塔',
    };
    const onStatuses = (event: Event) => {
      const detail = (event as CustomEvent).detail;
      if (detail && typeof detail === 'object') {
        const nextMap = detail as PlatformStatusMap;
        for (const [key, item] of Object.entries(nextMap)) {
          if (!item || typeof item !== 'object') continue;
          const st = String((item as any).state || '');
          const isReady = st === 'ready';
          const wasReady = prevPlatformReadyRef.current[key] === true;
          prevPlatformReadyRef.current[key] = isReady;
          // 仅在原已就绪且会话文件仍在（非手动退出）但状态翻转为失效时发出提示
          if (
            wasReady &&
            !isReady &&
            Boolean((item as any).saved) &&
            !Boolean((item as any).offline) &&
            ['expired', 'login_required', 'error'].includes(st) &&
            key !== 'fengshen'
          ) {
            const ver = String((item as any).session_version || st);
            const alertKey = `auth-expired:${key}:${ver}:${st}`;
            if (!seenTaskAlertKeysRef.current.has(alertKey)) {
              seenTaskAlertKeysRef.current.add(alertKey);
              const label = PLATFORM_NAMES[key] || key;
              const msg = String((item as any).message || `${label}登录态已失效，请重新认证`);
              const alertItem: TaskStatusAlert = {
                key: alertKey,
                taskId: '',
                kind: 'blocked',
                status: 'waiting_login',
                title: `${label}登录态已失效`,
                subtitle: msg,
                primarySystem: key as any,
                canOpenDir: false,
                needsAuth: true,
                createdAt: Date.now(),
              };
              setTaskAlerts(prev => [alertItem, ...prev.filter(x => x.key !== alertKey)].slice(0, 4));
            }
          }
        }
        setPlatformStatuses(prev =>
          arePlatformStatusMapsEqual(prev, nextMap)
            ? prev
            : nextMap,
        );
      }
    };
    window.addEventListener('workbench:platform-statuses', onStatuses);
    return () => window.removeEventListener('workbench:platform-statuses', onStatuses);
  }, []);

  const mountedPanelsRef = useRef({
    batches: false,
    fulltime: false,
    deductions: false,
    templates: false,
    riderArchive: false,
    overdue: false,
    priceTask: false,
    priceArchive: false,
    penaltyDetail: false,
    pickup: false,
    scheduledTasks: false,
    accounts: false,
  });
  if (workspaceView === 'create' && taskKind === 'payroll' && canPayroll) {
    if (payrollSubView === 'batches') mountedPanelsRef.current.batches = true;
    else if (payrollSubView === 'fulltime') mountedPanelsRef.current.fulltime = true;
    else if (payrollSubView === 'deductions') mountedPanelsRef.current.deductions = true;
    else if (payrollSubView === 'templates') mountedPanelsRef.current.templates = true;
  } else if (workspaceView === 'create' && taskKind === 'generate' && canReports) {
    if (activeReportId === 'price_archive') mountedPanelsRef.current.priceArchive = true;
    else if (activeReportId === 'overdue_review') mountedPanelsRef.current.overdue = true;
    else if (activeReportId === 'price_task') mountedPanelsRef.current.priceTask = true;
    else if (activeReportId === 'penalty_detail') mountedPanelsRef.current.penaltyDetail = true;
    else mountedPanelsRef.current.riderArchive = true;
  } else if (workspaceView === 'pickup') {
    mountedPanelsRef.current.pickup = true;
  } else if (workspaceView === 'scheduled-tasks') {
    mountedPanelsRef.current.scheduledTasks = true;
  } else if (workspaceView === 'accounts' && isAdmin) {
    mountedPanelsRef.current.accounts = true;
  }
  const mountedPanels = mountedPanelsRef.current;

  useEffect(() => {
    if (!canPayroll || taskKind !== 'payroll') return;
    const timer = setTimeout(() => {
      void import('./components/SystemTemplatesPanel').then(m => m.preloadSystemTemplates(false));
    }, 600);
    return () => clearTimeout(timer);
  }, [canPayroll, taskKind]);
  const openTaskCenterFromCurrent = (options?: { focusId?: string; highlightId?: string }) => {
    const returnTarget = buildTaskReturnTarget({
      workspaceView,
      taskKind,
      downloadPlatform,
      payrollSubView,
      reportId: activeReportId,
    });
    if (returnTarget) {
      setTaskReturnTarget(returnTarget);
    }
    if (options?.focusId) {
      setTaskFocusRecordId(options.focusId);
    }
    if (options?.highlightId) {
      setTaskHighlightId(options.highlightId);
    }
    setHistoryAll(true);
    setTaskKind('download');
    navigateWorkspace('history');
  };

  const openPayrollBatch = (batchId: string) => {
    try {
      sessionStorage.setItem('payroll_queue_focus_id', batchId);
    } catch {}
    setPayrollSubView('batches');
    setTaskKind('payroll');
    navigateWorkspace('create');
    window.dispatchEvent(new CustomEvent('payroll-queue:focus', { detail: { id: batchId } }));
  };

  const executeShellAction = (action: ShellCommandAction) => {
    setMobileNavOpen(false);
    React.startTransition(() => {
      if (action.type === 'platform') {
        setTaskReturnTarget(null);
        openDownloadModule(action.platform);
        return;
      }
      if (action.type === 'report') {
        setTaskReturnTarget(null);
        openReportModule(action.reportId);
        return;
      }
      if (action.type === 'payroll') {
        setTaskReturnTarget(null);
        setPayrollSubView(action.subView);
        setTaskKind('payroll');
        navigateWorkspace('create');
        return;
      }
      if (action.type === 'workspace') {
        if (action.view === 'history') {
          openTaskCenterFromCurrent();
        } else {
          setTaskReturnTarget(null);
          navigateWorkspace(action.view);
        }
        return;
      }
      if (action.type === 'open-dock') {
        navigateWorkspace('platform-auth');
        if (action.source) {
          window.dispatchEvent(new CustomEvent('workbench:connections', { detail: action.source }));
        }
        return;
      }
      if (action.type === 'open-logs') {
        setLogDrawerOpen(true);
        return;
      }
      if (action.type === 'toggle-sidebar') {
        toggleSidebarCollapsed();
      }
    });
  };
  const [downloadNavigation, setDownloadNavigation] = useState({ view: 'create' as 'create' | 'history', version: 0 });
  const uploadSubmission = useRef(false);
  const [payrollPreparation, setPayrollPreparation] = useState<PayrollPreparationState | null>(null);

  // 小象自动核算自动切换账号失败时，右下角提示完成商翼认证。
  useEffect(() => {
    const request = payrollPreparation?.auth_required;
    if (!payrollPreparation || !request) return;
    const key = `payroll-auth:${payrollPreparation.id}:${request.account_type || 'baize'}`;
    if (seenTaskAlertKeysRef.current.has(key)) return;
    seenTaskAlertKeysRef.current.add(key);
    const item: TaskStatusAlert = {
      key,
      taskId: '',
      kind: 'blocked',
      status: 'waiting_login',
      title: '商翼账号需要验证',
      subtitle: request.message || '请完成商翼账号认证后重新发起任务',
      primarySystem: request.source || 'baize',
      canOpenDir: false,
      needsAuth: true,
      createdAt: Date.now(),
    };
    setTaskAlerts(prev => [item, ...prev.filter(x => x.key !== key)].slice(0, 4));
  }, [payrollPreparation?.id, payrollPreparation?.auth_required]);
  useEffect(() => {
    setPayrollPreparation(null);
    const linkedBatch = new URLSearchParams(window.location.search).get('batch');
    let savedPrepId: string | null = null;
    try { savedPrepId = localStorage.getItem(`payroll_preparation_${workspaceId}`); } catch {}
    const id = linkedBatch && /^[a-f0-9]{32}$/.test(linkedBatch) ? linkedBatch : savedPrepId;
    if (!id) return;
    let active = true;
    fetchWithAuth(`/api/parttime/preparations/${id}`).then(r => r.ok ? r.json() : null)
      .then(value => { if (active && value) { setPayrollPreparation(value); try { localStorage.setItem(`payroll_preparation_${workspaceId}`, value.id); } catch {} } }).catch(() => {});
    return () => { active = false; };
  }, [workspaceId]);

  const [runningTask, setRunningTask] = useState<string | null>(null);
  const executionSequence = useRef(0);
  const [isRiderSourceUploading, setIsRiderSourceUploading] = useState(false);
  const [lastRiderSourcesOutput, setLastRiderSourcesOutput] = useState<string | null>(null);
  const [lastShangyiOutput, setLastShangyiOutput] = useState<string | null>(null);
  const [lastOutputFolder, setLastOutputFolder] = useState<string | null>(() => {
    try { return localStorage.getItem(`lastOutputFolder_${workspaceId}`) || null; } catch { return null; }
  });
  const [lastRunResult, setLastRunResult] = useState<RunResult | null>(null);
  useEffect(() => {
    if (!payrollPreparation || runningTask || !['preparing', 'calculating', 'stopping'].includes(payrollPreparation.status)) return;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout>;
    const controller = new AbortController();
    const poll = async () => {
      try {
        const response = await fetchWithAuth(`/api/parttime/preparations/${payrollPreparation.id}`, { signal: controller.signal });
        if (response.ok && !stopped) {
          const value = await response.json();
          setPayrollPreparation(value);
          if (value.result?.output) { setLastOutputFolder(value.result.output); try { localStorage.setItem(`lastOutputFolder_${workspaceId}`, value.result.output); } catch {} }
          if (!['preparing', 'calculating', 'stopping'].includes(value.status)) return;
        }
      } catch { /* Preserve the last known state while the network reconnects. */ }
      if (!stopped) timer = setTimeout(poll, 3000);
    };
    void poll();
    return () => { stopped = true; controller.abort(); clearTimeout(timer); };
  }, [payrollPreparation?.id, payrollPreparation?.status, runningTask, workspaceId]);


  const isRunning = runningTask !== null;
  const [progressMap, setProgressMap] = useState<Record<string, number>>({});
  const [progressTextMap, setProgressTextMap] = useState<Record<string, string>>({});

  const progress = progressMap['core'] || 0;
  const progressText = progressTextMap['core'] || '等待开始';

  const setProgress = (val: number, target: string = "core") => {
    if (target === 'download_rider_sources' || target === 'download_shangyi_employees') target = 'core';
    setProgressMap(prev => ({ ...prev, [target]: val }));
  };

  const _setProgressText = (text: string, target: string = "core") => {
    if (target === 'download_rider_sources' || target === 'download_shangyi_employees') target = 'core';
    setProgressTextMap(prev => ({ ...prev, [target]: text }));
  };
  
  const [activePrompt, setActivePrompt] = useState<{ uuid: string; title: string; message: string } | null>(null);
  const [fengshenLoginRequest, setFengshenLoginRequest] = useState(0);
  const [downloadAccountId, setDownloadAccountId] = useState<string | undefined>();
  useEffect(() => { setFengshenLoginRequest(0); }, [workspaceId]);
  const [fengshenAuthStatus, setFengshenAuthStatus] = useState<FengshenAuthStatus | null>(null);
  fengshenAuthStatusRef.current = fengshenAuthStatus;
  const [fengshenAuthEvent, setFengshenAuthEvent] = useState<FengshenAuthStatus | null>(null);

  useEffect(() => {
    syncGlobalPlatformAuth(platformStatuses, fengshenAuthStatus);
  }, [platformStatuses, fengshenAuthStatus]);

  const [logsMap, setLogsMap] = useState<Record<string, LogEntry[]>>({});

  const logs = logsMap['core'] || [{ text: theme.log_init, level: "INFO" }];

  const setLogs = (updater: any, target: string = activeMenu) => {
    if (target === 'download_rider_sources' || target === 'download_shangyi_employees') target = 'core';
    // Determine the target menu. If this is called from within an async task,
    // we should ideally use the action name but for simplicity we can use activeMenu.
    // To make it robust, we'll keep activeMenu.
    setLogsMap(prev => {
        const prevLogs = prev[target] || [{ text: theme.log_init, level: "INFO" }];
        const newLogs = typeof updater === "function" ? updater(prevLogs) : updater;
        return { ...prev, [target]: newLogs };
    });
  };

  const [activeTab, setActiveTab] = useState<"task" | "output">("output");
  const [downloadPrefill, setDownloadPrefill] = useState<{
    cities?: string[];
    start?: string;
    end?: string;
    datasets?: string[];
    taskKind?: 'download' | 'generate';
    token?: number;
  } | null>(null);

  const handleNavigateGenerate = (cities: string[], start?: string, end?: string) => {
    openDownloadModule('fengshen');
    setDownloadPrefill({
      cities,
      start,
      end,
      datasets: ['payment_binding'],
      taskKind: 'download',
      token: Date.now(),
    });
    showToast(
      cities.length
        ? `已带入 ${cities.length} 个城市至「风神数据 / 支付绑定」，请确认月份后提交`
        : '已跳转至「风神数据 / 支付绑定」',
      'info',
    );
  };

  const handleNavigatePayroll = (city?: string) => {
    if (city) {
      setAppConfig(prev => ({ ...prev, city }));
    }
    setPayrollSubView('batches');
    setTaskKind('payroll');
    navigateWorkspace('create');
    showToast(city ? `已切换至兼职薪资核算，目标城市：${city}` : '已切换至兼职薪资核算', 'info');
  };

  const [rawTaskQueue, setRawTaskQueue] = useState<TaskItem[]>([]);
  const isLegacyBindSystemTask = (t: TaskItem) => {
    if (t.isSalaryBind) return true;
    const name = (t.name || '').trim();
    const lowerName = name.toLowerCase();
    return (
      name === '绑定' ||
      name === '发薪工具' ||
      lowerName === 'salary_bind' ||
      lowerName === 'rider_bind'
    );
  };
  const taskQueue = rawTaskQueue.filter(t => !isLegacyBindSystemTask(t));
  const setTaskQueue = (value: TaskItem[] | ((prev: TaskItem[]) => TaskItem[])) => {
    const filterFn = (list: TaskItem[]) => list.filter(t => !isLegacyBindSystemTask(t));
    if (typeof value === 'function') {
      setRawTaskQueue(prev => filterFn(value(prev)));
    } else {
      setRawTaskQueue(filterFn(value));
    }
  };
  const [uploadStatus, setUploadStatus] = useState<any | null>(null);

  const seenProgressTexts = useRef<Set<string>>(new Set());
  const seenLogs = useRef<Set<string>>(new Set());

  const isMuttering = (text: string) => {
    return (
      text.includes("...")
    );
  };

  const setProgressText = (text: string, target: string = "core") => {
    if (isMuttering(text)) {
      if (seenProgressTexts.current.has(text)) return;
      seenProgressTexts.current.add(text);
    }
    // Also add to logs since the frontend can sometimes duplicate
    _setProgressText(text, target);
  };

  const [appConfig, setAppConfig] = useState<AppConfig>(() => {
    const defaultState: AppConfig = {
      city: "",
      payrollSourceMode: "fengshen",
      payrollExcludeSeparation: true,
      payrollMatchMode: "auto",
      payrollSkipPaymentBinding: false,
      sourcePath: "./uploads",
      basePath: "",
      cities: [],
      enableInterceptor: false,
      enableCrossStationMerge: false,
    };
    let saved: string | null = null;
    try { saved = localStorage.getItem("appConfig"); } catch {}
    if (saved) {
      try {
        const parsed = JSON.parse(saved);
        delete parsed.cycle;
        delete parsed.cycles;
        parsed.payrollSourceMode = restorePayrollSourceMode(parsed);
        if (parsed.payrollMatchMode === "station_id" || parsed.payrollMatchMode === "id_only" || parsed.payrollMatchMode === "cross_station" || parsed.payrollMatchMode === "auto") {
          parsed.payrollMatchMode = parsed.payrollMatchMode;
        } else if (parsed.enableCrossStationMerge) {
          parsed.payrollMatchMode = "cross_station";
        } else {
          parsed.payrollMatchMode = "auto";
        }
        parsed.enableCrossStationMerge = parsed.payrollMatchMode === "cross_station";
        delete parsed.payrollSourceModeSelected;
        return { ...defaultState, ...parsed };
      } catch (e) {
        console.error("Failed to parse appConfig from localStorage", e);
      }
    }
    return defaultState;
  });

  const [directoryCities,setDirectoryCities]=useState<string[]>([]);
  const appStationDirectory=useStationDirectory(appConfig.payrollSourceMode==='xiaoxiang'?'xiaoxiang':'fengshen',fetchWithAuth);
  const [directoryMessage,setDirectoryMessage]=useState('');
  useEffect(() => {
    const controller=new AbortController();
    let sequence=0;
    const accept=(data:any)=>{
      if(controller.signal.aborted || !Array.isArray(data.cities))return;
      setDirectoryCities([...new Set<string>(data.cities.map((c:any)=>c.name).filter((name:any)=>typeof name==='string'))]);
      setDirectoryMessage(data.cities_source==='config'?'当前为本机城市缓存，平台授权范围待刷新确认':'城市来自平台目录；历史归属仍可核对');
    };
    setDirectoryCities([]);
    const lighthouse=appConfig.payrollSourceMode==='xiaoxiang';
    const update=(event:Event)=>{if(!lighthouse){sequence++;accept((event as CustomEvent).detail);}};
    const read=(refresh=false)=>{const request=++sequence;void fetchWithAuth(lighthouse?`/api/workbench/deduction-stations?platform=xiaoxiang${refresh?'&refresh=1':''}`:`/api/fengshen-downloads/options?${refresh?'refresh=1':'cached=1'}`,{signal:controller.signal}).then(r=>{if(!r.ok)throw Error();return r.json();}).then(data=>{if(request===sequence)accept(data);}).catch(()=>{if(!controller.signal.aborted && request===sequence){setDirectoryCities([]);setDirectoryMessage('城市目录读取失败，请重试；未使用固定城市列表');}});};
    const changed=()=>{setDirectoryCities([]);read(true);};
    window.addEventListener('workbench:city-directory',update);
    window.addEventListener('workbench:platform-session-changed',changed);
    window.addEventListener('workbench:refresh-city-directory',changed);
    read();
    return()=>{controller.abort();window.removeEventListener('workbench:city-directory',update);window.removeEventListener('workbench:platform-session-changed',changed);window.removeEventListener('workbench:refresh-city-directory',changed);};
  }, [appConfig.payrollSourceMode,workspaceId]);

  const isLoadedRef = React.useRef(false);

  useEffect(() => {
    const fetchWithRetry = async (url: string, retries = 5, delay = 1000) => {
      for (let i = 0; i < retries; i++) {
        try {
          const res = await fetchWithAuth(url);
          const ct = res.headers.get("content-type");
          if (res.ok && ct && ct.includes("application/json")) return res;
        } catch (e) {
          // ignore loop catch
        }
        if (i < retries - 1) await new Promise((r) => setTimeout(r, delay));
      }
      throw new Error("Network response was not ok or not JSON");
    };

    fetchWithRetry("/api/default_paths", 10, 2000)
      .then((res) => res.json())
      .then((defaultData) => {
        fetchWithRetry("/api/config", 2, 1000)
          .then((res) => res.json())
          .then((data) => {
            if (data && Object.keys(data).length > 0 && !data.error) {
              setAppConfig((prev) => {
                let newConfig = { ...prev, ...data };
                if (prev.cities && prev.cities.length > 0) {
                  newConfig.cities = prev.cities;
                }
                if (
                  !newConfig.sourcePath ||
                  newConfig.sourcePath === "./data" ||
                  newConfig.sourcePath === "/mock/data" ||
                  /dist[\\/]data$/i.test(newConfig.sourcePath) ||
                  /[\\/]applet[\\/]data[\\/]/i.test(newConfig.sourcePath) ||
                  /[\\/]三亚$/i.test(newConfig.sourcePath)
                ) {
                  newConfig.sourcePath = defaultData.dataPath;
                }
                return newConfig;
              });
            } else {
              setAppConfig((prev) => {
                let newConfig = { ...prev };
                if (
                  !newConfig.sourcePath ||
                  newConfig.sourcePath === "./data" ||
                  newConfig.sourcePath === "/mock/data" ||
                  /dist[\\/]data$/i.test(newConfig.sourcePath) ||
                  /[\\/]applet[\\/]data[\\/]/i.test(newConfig.sourcePath) ||
                  /[\\/]三亚$/i.test(newConfig.sourcePath)
                ) {
                  newConfig.sourcePath = defaultData.dataPath;
                }
                return newConfig;
              });
            }
          })
          .catch((err) => {
            console.error("Failed to load config from backend", err);
          })
          .finally(() => {
            isLoadedRef.current = true;
          });
      })
      .catch((err) => {
        console.error("Failed to fetch default_paths", err);
        isLoadedRef.current = true;
      });
  }, []);

  useEffect(() => {
    if (!isLoadedRef.current) return;
    try { localStorage.setItem("appConfig", JSON.stringify(appConfig)); } catch {}
    fetchWithAuth("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(appConfig),
    }).catch((err) => console.error("Failed to save config to backend", err));
  }, [appConfig]);

  const appendLog = (text: string, level: LogEntry["level"] = "INFO", target: string = activeMenu) => {
    if (isMuttering(text)) {
      if (seenLogs.current.has(text)) return;
      seenLogs.current.add(text);
    }
    setLogs((prev: any) => [...prev, { text, level }], target);
  };

  const [toastMsg, setToastMsg] = useState<{
    id: number;
    text: string;
    type: string;
    actionLabel?: string;
    onAction?: () => void;
  } | null>(null);
  const showToast = (
    text: string,
    type: string = "info",
    options?: { actionLabel?: string; onAction?: () => void; durationMs?: number },
  ) => {
    const id = Date.now();
    setToastMsg({
      id,
      text,
      type,
      actionLabel: options?.actionLabel,
      onAction: options?.onAction,
    });
    setTimeout(
      () => setToastMsg((prev) => (prev && prev.id === id ? null : prev)),
      options?.durationMs ?? (options?.actionLabel ? 5500 : 3200),
    );
  };

  const handleTaskRecordsPolled = (
    records: TaskNotificationRecord[],
    summary: { activeCount: number; attentionCount: number; readyCount: number },
  ) => {
    setActiveDownloadCount(summary.activeCount);
    setTaskAttentionCount(summary.attentionCount);
    if (taskSnapshotRef.current === null && taskHydratedAtRef.current === null) {
      taskHydratedAtRef.current = Date.now();
    }
    // 保留刚提交但尚未落盘返回的任务 ID，避免快失败/快完成任务漏掉通知
    const nowTs = Date.now();
    const seededPrev = taskSnapshotRef.current ? new Map(taskSnapshotRef.current) : null;
    if (seededPrev) {
      for (const [subId, exp] of submittedTaskIdsRef.current.entries()) {
        if (exp <= nowTs) {
          submittedTaskIdsRef.current.delete(subId);
        } else if (!seededPrev.has(subId)) {
          seededPrev.set(subId, 'queued');
        }
      }
    }
    const { alerts, nextSnapshot } = detectTaskNotifications(
      seededPrev,
      records,
      seenTaskAlertKeysRef.current,
      { hydratedAt: taskHydratedAtRef.current ?? undefined },
    );
    // 已出现在列表中的提交 ID 移除临时跟踪；未出现的继续保活直到过期
    for (const [subId, exp] of submittedTaskIdsRef.current.entries()) {
      if (nextSnapshot.has(subId) || exp <= nowTs) {
        submittedTaskIdsRef.current.delete(subId);
      } else {
        nextSnapshot.set(subId, 'queued');
      }
    }
    taskSnapshotRef.current = nextSnapshot;
    const filteredAlerts = filterSuppressedTaskAlerts(
      alerts,
      isFengshenExportAuthActive(fengshenAuthStatusRef.current),
    );
    if (filteredAlerts.length > 0) {
      for (const item of filteredAlerts) {
        seenTaskAlertKeysRef.current.add(item.key);
      }
      setTaskAlerts(prev => {
        const existingKeys = new Set(prev.map(item => item.key));
        const fresh = filteredAlerts.filter(item => !existingKeys.has(item.key));
        return [...fresh, ...prev].slice(0, 4);
      });
    }
  };

  // 全局任务中心后台轮询：无论当前停留在哪个页面，所有数据采集/业务报表任务的完成与失败都能及时弹出右下角通知
  useEffect(() => {
    if (!canCollection && !canReports && !isAdmin) return;
    let disposed = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let busy = false;
    let hasActiveNow = false;

    const schedule = (active: boolean, immediateDelayMs?: number) => {
      if (disposed) return;
      clearTimeout(timer);
      if (document.visibilityState !== 'visible') return;
      const delay = immediateDelayMs ?? (active ? 2000 : 6000);
      timer = setTimeout(() => void poll(active), delay);
    };

    const poll = async (forceFresh = false) => {
      if (disposed || busy) return;
      if (document.visibilityState !== 'visible') return;
      busy = true;
      try {
        const params = new URLSearchParams({
          page: '1',
          page_size: '50',
          archived: '0',
        });
        if (forceFresh || submittedTaskIdsRef.current.size > 0) {
          params.set('fresh', '1');
        }
        const response = await payrollFetchRef.current(
          `/api/workbench/task-center?${params}`,
          { cache: 'no-store', signal: AbortSignal.timeout(15000) },
        );
        if (!response.ok || disposed) {
          schedule(hasActiveNow);
          return;
        }
        const data = await response.json();
        if (disposed) return;
        const records = Array.isArray(data.records)
          ? (data.records as TaskNotificationRecord[])
          : [];
        const computed = computeTaskHeaderCounts(records);
        const activeCount = Math.max(computed.activeCount, Number(data.counts?.active) || 0);
        const summary = {
          activeCount,
          attentionCount: computed.attentionCount,
          readyCount: computed.readyCount,
        };
        hasActiveNow = activeCount > 0 || submittedTaskIdsRef.current.size > 0;
        handleTaskRecordsPolled(records, summary);
        schedule(hasActiveNow);
      } catch {
        schedule(false);
      } finally {
        busy = false;
      }
    };

    const onTaskSubmitted = (ev: Event) => {
      const detail = (ev as CustomEvent<{ id?: string; runs?: Array<{ id?: string }> }>).detail;
      const exp = Date.now() + 30000;
      const ids = new Set<string>();
      if (detail?.id) ids.add(String(detail.id));
      if (Array.isArray(detail?.runs)) {
        for (const r of detail.runs) {
          if (r?.id) ids.add(String(r.id));
        }
      }
      for (const id of ids) {
        submittedTaskIdsRef.current.set(id, exp);
        if (taskSnapshotRef.current && !taskSnapshotRef.current.has(id)) {
          taskSnapshotRef.current.set(id, 'queued');
        }
      }
      hasActiveNow = true;
      schedule(true, 600);
    };

    const onVisible = () => {
      if (document.visibilityState === 'visible') {
        clearTimeout(timer);
        void poll(true);
      }
    };

    window.addEventListener('workbench:task-submitted', onTaskSubmitted);
    document.addEventListener('visibilitychange', onVisible);
    void poll(false);
    return () => {
      disposed = true;
      clearTimeout(timer);
      window.removeEventListener('workbench:task-submitted', onTaskSubmitted);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [workspaceId, canCollection, canReports, isAdmin]);

  // 兼职核算只在批次最终成功/失败时通知；准备资料与下载阶段不打扰。
  useEffect(() => {
    if (!canPayroll) return;
    let disposed = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let busy = false;
    const activeStatuses = new Set(['queued', 'preparing', 'calculating', 'stopping']);
    const schedule = (active: boolean) => {
      if (disposed) return;
      clearTimeout(timer);
      const delay = document.visibilityState === 'visible' && active ? 3000 : 12000;
      timer = setTimeout(() => void poll(), delay);
    };
    const poll = async () => {
      if (disposed || busy) return;
      busy = true;
      try {
        const response = await payrollFetchRef.current('/api/parttime/queue?detail_id=0', {
          cache: 'no-store',
          signal: AbortSignal.timeout(15000),
        });
        if (!response.ok) {
          schedule(false);
          return;
        }
        const data = await response.json();
        const tasks = Array.isArray(data.tasks) ? (data.tasks as Array<Record<string, any>>) : [];
        const next = new Map<string, string>();
        for (const task of tasks) {
          if (task?.id) next.set(String(task.id), String(task.status || ''));
        }
        const previous = payrollQueueSnapshotRef.current;
        if (previous === null && payrollHydratedAtRef.current === null) {
          payrollHydratedAtRef.current = Date.now();
        }
        payrollQueueSnapshotRef.current = next;
        const waitSystems: Record<string, string> = {
          白泽: 'baize', 风神: 'fengshen', 新蓝橙: 'lanorange_mdr',
        };
        const waitCards: TaskStatusAlert[] = [];
        for (const task of tasks) {
          const id = String(task?.id || '');
          const wait = task?.auth_wait as Record<string, any> | undefined;
          if (!id || !wait || !activeStatuses.has(String(task.status || ''))) continue;
          const source = String(wait.source || '').trim();
          const fallbackName = String(task.template_name || '').replace(/\.xlsx?$/i, '');
          const label = String((task.plan as Record<string, any> | undefined)?.city || fallbackName || '兼职核算');
          const since = Number(wait.since) || 0;
          const minutes = since ? Math.max(0, Math.floor((Date.now() / 1000 - since) / 60)) : 0;
          waitCards.push({
            key: `payroll:waitlogin:${id}:${source || 'platform'}`,
            taskId: '',
            kind: 'blocked',
            status: 'waiting_login',
            title: `${label} · 等待${source || '平台'}登录`,
            subtitle: wait.verification
              ? '需要完成短信或页面验证，完成后自动继续'
              : `资料准备已暂停，完成认证后自动继续${minutes ? `（已等待 ${minutes} 分钟）` : ''}`,
            primarySystem: waitSystems[source] || 'fengshen',
            canOpenDir: false,
            needsAuth: true,
            createdAt: Date.now(),
            payrollBatchId: id,
          });
        }
        const visibleWaitCards = filterSuppressedTaskAlerts(
          waitCards,
          isFengshenExportAuthActive(fengshenAuthStatusRef.current),
        );
        setTaskAlerts(prev => {
          const hadWait = prev.some(item => item.key.startsWith('payroll:waitlogin:'));
          if (!hadWait && visibleWaitCards.length === 0) return prev;
          const activeKeys = new Set(visibleWaitCards.map(card => card.key));
          const kept = prev.filter(item => !item.key.startsWith('payroll:waitlogin:') || activeKeys.has(item.key));
          const refreshed = visibleWaitCards.map(card => {
            const existing = kept.find(item => item.key === card.key);
            return existing ? { ...existing, subtitle: card.subtitle } : card;
          });
          return [...refreshed, ...kept.filter(item => !activeKeys.has(item.key))].slice(0, 4);
        });
        if (previous) {
          const alerts: TaskStatusAlert[] = [];
          const hydratedAt = payrollHydratedAtRef.current;
          for (const task of tasks) {
            const id = String(task?.id || '');
            const status = String(task?.status || '');
            const before = id ? previous.get(id) : undefined;
            const createdMs = task?.created_at ? Date.parse(String(task.created_at)) : NaN;
            const freshCompletedOrFailed =
              !before &&
              hydratedAt !== null &&
              Number.isFinite(createdMs) &&
              createdMs >= hydratedAt - 5000;
            if (!id || before === status || (!freshCompletedOrFailed && (!before || !activeStatuses.has(before)))) continue;
            if (status !== 'completed' && status !== 'error' && status !== 'interrupted') continue;
            const key = `payroll:${id}:${status}`;
            if (seenTaskAlertKeysRef.current.has(key)) continue;
            seenTaskAlertKeysRef.current.add(key);
            const fallbackName = String(task.template_name || '').replace(/\.xlsx?$/i, '');
            const label = String((task.plan as Record<string, any> | undefined)?.city || fallbackName || '兼职核算');
            const failedTitle =
              status === 'interrupted' ? '兼职核算中断' : status === 'error' ? '兼职核算失败' : '兼职核算完成';
            const batchId = String(task?.batch_id || '');
            alerts.push({
              key,
              taskId: batchId ? `payroll_${batchId}` : id,
              kind: status === 'completed' ? 'completed' : 'blocked',
              status,
              title: `${label} · ${failedTitle}`,
              subtitle:
                status === 'completed'
                  ? '核算完成，可下载结果'
                  : String(task.current_action || '核算未完成，请查看执行日志'),
              primarySystem: 'payroll',
              canOpenDir: status === 'completed' && Boolean(batchId),
              needsAuth: false,
              createdAt: Date.now(),
              payrollBatchId: id,
            });
          }
          if (alerts.length > 0) {
            setTaskAlerts(prev => {
              const existingKeys = new Set(prev.map(item => item.key));
              const fresh = alerts.filter(item => !existingKeys.has(item.key));
              return [...fresh, ...prev].slice(0, 4);
            });
          }
        }
        schedule(tasks.some(task => activeStatuses.has(String(task?.status || ''))));
      } catch {
        schedule(false);
      } finally {
        busy = false;
      }
    };
    const onVisible = () => {
      if (document.visibilityState === 'visible') {
        clearTimeout(timer);
        void poll();
      }
    };
    document.addEventListener('visibilitychange', onVisible);
    void poll();
    return () => {
      disposed = true;
      clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [workspaceId, canPayroll]);

  const dismissedExportChallengeRef = useRef<Set<string>>(new Set());

  // 风神短信自动发送 / 各平台登录态失效右下角弹窗与系统通知
  useEffect(() => {
    const onFengshenAuthAlert = (ev: Event) => {
      const detail = (ev as CustomEvent<FengshenAuthStatus & { __forceShow?: boolean }>).detail;
      if (!detail) return;
      fengshenAuthStatusRef.current = detail;
      if (detail.state === 'ready' || !detail.challenge_id) {
        dismissedExportChallengeRef.current.clear();
        setTaskAlerts(prev => prev.filter(item => !item.key.startsWith('auth:fengshen:')));
        return;
      }
      const isExport = detail.purpose === 'export';
      if (isExport) {
        const alertKey = `auth:fengshen:export:${detail.challenge_id}`;
        if (detail.__forceShow) {
          dismissedExportChallengeRef.current.delete(detail.challenge_id);
        } else if (dismissedExportChallengeRef.current.has(detail.challenge_id)) {
          setTaskAlerts(prev => filterSuppressedTaskAlerts(prev, true));
          return;
        }
        const subtitle =
          detail.stage === 'verifying'
            ? '正在提交安全验证码，请稍候…'
            : detail.stage === 'sending'
              ? '正在发送导出安全验证码…'
              : detail.message || '骑手信息导出需安全校验，验证码已自动发送至平台绑定手机，请输入 6 位验证码';
        const item: TaskStatusAlert = {
          key: alertKey,
          taskId: '',
          kind: 'blocked',
          status: 'waiting_login',
          title: '风神导出安全验证',
          subtitle,
          primarySystem: 'fengshen',
          canOpenDir: false,
          needsAuth: false,
          createdAt: Date.now(),
          inlineAuth: {
            challengeId: detail.challenge_id,
            stage: detail.stage || 'sms_sent',
            phoneMask: detail.phone_mask || '',
            canSend: detail.can_send,
            canVerify: detail.can_verify,
            retryAfter: detail.retry_after || 0,
            purpose: 'export',
            busy: detail.busy,
          },
        };
        setTaskAlerts(prev => {
          const cleaned = filterSuppressedTaskAlerts(prev, true);
          const idx = cleaned.findIndex(x => x.key === alertKey);
          if (idx >= 0) {
            const next = [...cleaned];
            next[idx] = { ...cleaned[idx], ...item, createdAt: cleaned[idx].createdAt };
            return next;
          }
          return [item, ...cleaned.filter(x => !x.key.startsWith('auth:fengshen:export:'))].slice(0, 4);
        });
        return;
      }
      const alertKey = `auth:fengshen:${detail.challenge_id}:${detail.stage || ''}`;
      if (seenTaskAlertKeysRef.current.has(alertKey)) return;
      seenTaskAlertKeysRef.current.add(alertKey);
      const title = '风神登录态已失效';
      const subtitle =
        detail.stage === 'sms_sent'
          ? detail.message || '短信验证码已自动发送至绑定手机，请输入 6 位验证码'
          : detail.message || '请完成短信验证后恢复任务执行';
      const item: TaskStatusAlert = {
        key: alertKey,
        taskId: '',
        kind: 'blocked',
        status: 'waiting_login',
        title,
        subtitle,
        primarySystem: 'fengshen',
        canOpenDir: false,
        needsAuth: true,
        createdAt: Date.now(),
      };
      setTaskAlerts(prev => [item, ...prev.filter(x => x.key !== alertKey)].slice(0, 4));
    };
    window.addEventListener('workbench:fengshen-auth-alert', onFengshenAuthAlert);
    const onTaskAlert = (event: Event) => {
      const detail = (event as CustomEvent<TaskStatusAlert>).detail;
      if (!detail || !detail.key) return;
      const normalized: TaskStatusAlert = {
        ...detail,
        kind: detail.kind || (detail.status === 'completed' ? 'completed' : 'blocked'),
      };
      setTaskAlerts(prev => [normalized, ...prev.filter(item => item.key !== normalized.key)].slice(0, 4));
    };
    window.addEventListener('workbench:task-alert', onTaskAlert);
    return () => {
      window.removeEventListener('workbench:fengshen-auth-alert', onFengshenAuthAlert);
      window.removeEventListener('workbench:task-alert', onTaskAlert);
    };
  }, []);

  const handleVerifyInlineExportAuth = async (
    alert: TaskStatusAlert,
    code: string,
  ): Promise<{ ok: boolean; message?: string }> => {
    const challengeId = alert.inlineAuth?.challengeId;
    if (!challengeId) {
      return { ok: false, message: '验证会话已过期，请刷新任务状态' };
    }
    const result = await requestFengshenAuth<{ ok?: boolean; message?: string }>(
      workspaceId,
      'verify',
      { challenge_id: challengeId, code },
      fetch,
      true,
    );
    try {
      const latest = await requestFengshenAuth<FengshenAuthStatus>(
        workspaceId,
        'status',
        undefined,
        fetch,
        true,
      );
      setFengshenAuthStatus(latest);
      if (latest.state === 'ready' || !latest.challenge_id) {
        dismissedExportChallengeRef.current.clear();
        setTaskAlerts(prev => prev.filter(item => !item.key.startsWith('auth:fengshen:')));
        showToast('风神导出安全验证已通过，任务继续执行', 'success');
        return { ok: true, message: '验证通过' };
      }
      window.dispatchEvent(new CustomEvent('workbench:fengshen-auth-alert', { detail: latest }));
    } catch {
      // Status refresh is best-effort; FengshenLoginModal poller will also sync.
    }
    if (result?.ok) {
      showToast(result.message || '验证码已提交，正在恢复导出', 'success');
      return { ok: true, message: result.message || '验证码已提交，正在校验…' };
    }
    return { ok: false, message: result?.message || '验证码校验失败，请核对后重试' };
  };

  const handleResendInlineExportAuth = async (
    alert: TaskStatusAlert,
  ): Promise<{ ok: boolean; message?: string }> => {
    const challengeId = alert.inlineAuth?.challengeId;
    if (!challengeId) {
      return { ok: false, message: '验证会话已过期，请刷新任务状态' };
    }
    const result = await requestFengshenAuth<{ ok?: boolean; message?: string }>(
      workspaceId,
      'send',
      { challenge_id: challengeId, phone: '' },
      fetch,
      true,
    );
    try {
      const latest = await requestFengshenAuth<FengshenAuthStatus>(
        workspaceId,
        'status',
        undefined,
        fetch,
        true,
      );
      setFengshenAuthStatus(latest);
      window.dispatchEvent(new CustomEvent('workbench:fengshen-auth-alert', { detail: latest }));
    } catch {
      // Best-effort refresh.
    }
    return {
      ok: !!result?.ok,
      message: result?.message || (result?.ok ? '验证码已重新发送' : '重发验证码失败'),
    };
  };

  const resolveAlertDownloadFilename = (response: Response, fallback: string) => {
    const disposition = response.headers.get('content-disposition') || '';
    const utf8Match = disposition.match(/filename\*=UTF-8''([^;]+)/i);
    if (utf8Match?.[1]) {
      try {
        return decodeURIComponent(utf8Match[1]);
      } catch {
        // ignore decode error
      }
    }
    const plainMatch = disposition.match(/filename="?([^";]+)"?/i);
    return plainMatch?.[1] || fallback;
  };

  const handleDownloadAlertResult = async (alert: TaskStatusAlert) => {
    try {
      const isFulltime = alert.taskId.startsWith('ft_');
      const payrollBatchId = alert.taskId.startsWith('payroll_')
        ? alert.taskId.slice('payroll_'.length)
        : '';
      const url = isFulltime
        ? `/api/fulltime/queue/${encodeURIComponent(alert.taskId)}/download`
        : payrollBatchId
          ? `/api/fengshen-downloads/delivery-download?batch_id=${encodeURIComponent(payrollBatchId)}`
          : `/api/fengshen-downloads/records/${encodeURIComponent(alert.taskId)}/bundle`;
      const fallbackName = isFulltime
        ? `${(alert.title || '全职核算').replace(/[\\/:*?"<>|\r\n]+/g, '_')}_配送所得表.xlsx`
        : payrollBatchId
          ? `${(alert.title || '兼职核算').replace(/[\\/:*?"<>|\r\n]+/g, '_')}_核算结果.xlsx`
          : `${(alert.title || '任务结果').replace(/[\\/:*?"<>|\r\n]+/g, '_')}.zip`;
      const response = await fetchWithAuth(url, {
        cache: 'no-store',
        signal: AbortSignal.timeout(120000),
      });
      const filename = resolveAlertDownloadFilename(response, fallbackName);
      saveDownloadBlob(await readDownloadResponse(response, filename), filename);
      showToast(`已发起下载：${filename}`, 'success');
    } catch (error) {
      showToast(error instanceof Error ? error.message : '下载失败，请稍后重试', 'error');
    }
  };

  const handleOpenAlertDirectory = async (alert: TaskStatusAlert) => {
    const recordId = alert.taskId;
    if (!recordId) {
      showToast('当前任务暂无可用的本地结果目录', 'error');
      return;
    }
    if (recordId.startsWith('ft_')) {
      try {
        const res = await fetchWithAuth(`/api/fulltime/queue/${encodeURIComponent(recordId)}/open-dir`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: '{}',
          signal: AbortSignal.timeout(15000),
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.success) {
          showToast(`已打开目录：${data.path || ''}`, 'success');
          return;
        }
        if (data?.path) {
          if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
            await navigator.clipboard.writeText(data.path).catch(() => {});
            showToast(`已复制结果目录路径：${data.path}`, 'info');
            return;
          }
        }
        showToast(data?.detail || '打开本地目录失败，请确认结果文件仍存在', 'error');
        return;
      } catch {
        showToast('打开本地目录失败，请确认结果文件仍存在', 'error');
        return;
      }
    }
    try {
      const openRes = await fetchWithAuth('/api/workbench/task-center/directory/open', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ record_id: recordId }),
        signal: AbortSignal.timeout(15000),
      });
      if (openRes.ok) {
        showToast('已打开本地结果目录', 'success');
        return;
      }
    } catch {
      // Fallback to fetching directory path and copying.
    }
    try {
      const dirRes = await fetchWithAuth(
        `/api/workbench/task-center/directory?record_id=${encodeURIComponent(recordId)}`,
        { signal: AbortSignal.timeout(10000) },
      );
      if (dirRes.ok) {
        const info = await dirRes.json();
        if (info?.path) {
          if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
            await navigator.clipboard.writeText(info.path).catch(() => {});
            showToast(`已复制结果目录路径：${info.path}`, 'info');
            return;
          }
          showToast(`结果目录路径：${info.path}`, 'info');
          return;
        }
      }
    } catch {
      // ignore fallback error
    }
    showToast('打开本地目录失败，请确认结果文件仍存在', 'error');
  };

  const handleTaskSubmitted = (info: { id: string; name: string; autoJump: boolean }) => {
    openTaskCenterFromCurrent({ focusId: info.id, highlightId: info.id });
    showToast(`已提交「${info.name}」，已打开任务详情`, 'success');
  };

  const uploadExtractedFilesAndGetPath = async (
    initialFileList: { file: File; relativePath: string }[],
    downloadOnly = false,
  ): Promise<{ path: string, tasks: any[] } | null> => {
    if (!initialFileList || initialFileList.length === 0) {
      return null;
    }

    // Filter out irrelevant files before zipping to optimize cloud upload
    const allowedExtensions = ['.xls', '.xlsx', '.csv', '.txt'];
    const fileList = initialFileList.filter(f => 
      allowedExtensions.some(ext => f.relativePath.toLowerCase().endsWith(ext)) && 
      !f.relativePath.split('/').pop()?.startsWith('~') && 
      !f.relativePath.includes('.DS_Store')
    );

    if (fileList.length === 0) {
      showToast("目录中未找到表格文件(Excel/CSV)", "warn");
      return null;
    }

    try {
      setUploadStatus({
        active: true,
        stage: 'zipping',
        fileCount: fileList.length,
      });
      setLogs([
        {
          text: `>>> 📦 正在打包过滤后的有效表格文件并上传服务器... (共 ${fileList.length} 个文件)`,
          level: "INFO",
        },
      ]);
      setLogs((prev: any[]) => [
        ...prev,
        { text: `>>> 📦 打包中，请稍候...`, level: "INFO" },
      ]);
      const blob = await createUploadArchive(fileList, percent => setUploadStatus((prev: any) => prev ? {...prev, stage: 'zipping', percent} : null));

      const sizeStr = `${(blob.size / 1024 / 1024).toFixed(2)} MB`;
      setUploadStatus((prev: any) => prev ? { ...prev, stage: 'uploading', size: sizeStr, percent: 0 } : null);
      setLogs((prev: any[]) => [
        ...prev,
        {
          text: `>>> ☁️ 正在上传资料... (压缩包体积: ${sizeStr})`,
          level: "INFO",
        },
      ]);
      const formData = new FormData();
      formData.append("file", blob, "source.zip");


      setLogs((prev: any[]) => [
        ...prev,
        {
          text: `>>> 正在发送资料，传输完成后由服务器解包与检查目录...`,
          level: "INFO",
        },
      ]);
      const r = await uploadSource('/api/upload/source_zip', formData, workspaceId,
        percent => setUploadStatus((prev: any) => prev ? { ...prev, stage: 'uploading', percent } : null),
        () => setUploadStatus((prev: any) => prev ? { ...prev, stage: 'extracting', percent: 100 } : null));
      const ct = r.headers.get("content-type");
      if (!r.ok && (!ct || !ct.includes("application/json"))) {
        if (r.status === 413) throw new Error("文件体积过大，超出上传限制 (413)");
        throw new Error(`服务器异常 (${r.status})`);
      }
      const d = await r.json();

      if (d.success && d.path) {
        setUploadStatus((prev: any) => prev ? { ...prev, stage: 'success' } : null);
        setLogs((prev: any[]) => [
          ...prev,
          {
            text: downloadOnly ? '资料已上传，准备下载骑手原始资料' : `>>> 资料上传与目录整理完成，正在校验模板，自动识别范围并准备资料、核算...`,
            level: "SUCCESS",
          },
        ]);
        setTimeout(() => {
          setUploadStatus((prev: any) => prev?.stage === 'success' ? null : prev);
        }, 1200);
        return { path: d.path, tasks: d.tasks || [] };
      } else {
        throw new Error(d.error || "上传失败");
      }
    } catch (err: any) {
      setUploadStatus({
        active: true,
        stage: 'error',
        error: err.message || String(err),
      });
      setTimeout(() => {
        setUploadStatus(null);
      }, 6000);
      setLogs((prev: any[]) => [
        ...prev,
        { text: `>>> ❌ 处理出错: ${err}`, level: "ERROR" },
      ]);
      showToast("处理出错", "error");
      return null;
    }
  };

  const uploadFilesAndExecute = async (files: { file: File; relativePath: string }[]) => {
    if (!files.length || uploadSubmission.current) return;
    uploadSubmission.current = true;
    try {
      const groups = planPayrollUpload(files);
      let totalTasks = 0;
      let firstSubmittedId = '';
      for (const group of groups) {
        const uploaded = await uploadExtractedFilesAndGetPath(group.files);
        if (!uploaded) continue;
        let safeSession: Storage | undefined;
        try { safeSession = sessionStorage; } catch {}
        const attempt = prepareQueueSubmission(workspaceId, {
          source_path: uploaded.path,
          mode: group.mode,
          config: { ...appConfig },
        }, safeSession);
        const submitted = await sendQueueSubmission(workspaceId, attempt, fetchWithAuth, safeSession);
        totalTasks += submitted.tasks.length;
        const autoOpenTaskId = !firstSubmittedId && submitted.tasks[0]?.id ? submitted.tasks[0].id : undefined;
        if (autoOpenTaskId) firstSubmittedId = autoOpenTaskId;
        window.dispatchEvent(
          new CustomEvent('payroll-queue:changed', {
            detail: { tasks: submitted.tasks, autoOpenTaskId },
          }),
        );
      }
      setUploadStatus(null);
      appendLog(`已加入 ${totalTasks} 个核算任务，按提交顺序执行。`, 'INFO', 'core');
      window.dispatchEvent(new CustomEvent('payroll-queue:changed'));
      if (firstSubmittedId && (workspaceView !== 'create' || taskKind !== 'payroll' || payrollSubView !== 'batches')) {
        openPayrollBatch(firstSubmittedId);
      }
    } catch (error) {
      setUploadStatus(null);
      const message = error instanceof Error ? error.message : '模板无法读取';
      appendLog(message, 'ERROR', 'core');
      showToast(message, 'error');
    } finally {
      uploadSubmission.current = false;
    }
  };

  const recoveredQueueSubmission=useRef('');
  useEffect(()=>{
    let safeSession: Storage | undefined;
    try { safeSession = sessionStorage; } catch {}
    const attempt=pendingQueueSubmission(workspaceId,safeSession);
    if(!attempt||recoveredQueueSubmission.current===attempt.request_id)return;
    recoveredQueueSubmission.current=attempt.request_id;
    void sendQueueSubmission(workspaceId,attempt,fetchWithAuth,safeSession).then(()=>{
      window.dispatchEvent(new CustomEvent('payroll-queue:changed'));
      showToast('原提交已确认，核算队列已恢复。','info');
    }).catch(error=>showToast(error instanceof Error?error.message:'任务提交结果尚未确认','warn'));
  },[workspaceId]);

  const downloadRiderSources = async (file: File) => {
    if (isRunning || isRiderSourceUploading) return;
    setIsRiderSourceUploading(true);
    try {
      if (!file.name.toLowerCase().includes('template') || !file.name.toLowerCase().endsWith('.xlsx')) {
        throw new Error('请选择一个 .xlsx 薪资申请表（标准模板）文件');
      }
      const uploaded = await uploadExtractedFilesAndGetPath([{ file, relativePath: file.name }], true);
      if (!uploaded) return;
      const response = await fetchWithAuth('/api/parttime/fengshen/rider-sources/plan', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ path: uploaded.path }),
      });
      if (!response.ok) throw new Error('骑手资料模板预检接口不可用');
      const data = await response.json();
      if (!data.success) throw new Error(data.error || '骑手资料模板预检失败');
      await handleRun({ action: 'download_rider_sources', sourcePath: uploaded.path, city: data.plan.city });
    } catch (error) {
      const message = error instanceof Error ? error.message : '骑手资料下载未启动';
      appendLog(message, 'ERROR', 'core');
      showToast(message, 'error');
    } finally {
      setIsRiderSourceUploading(false);
    }
  };

  const handleRun = async (overrides?: Partial<AppConfig>) => {
    if (isRunning || (isRiderSourceUploading && overrides?.action !== 'download_rider_sources')) return;
    const executionId = ++executionSequence.current;
    
    seenProgressTexts.current.clear();
    seenLogs.current.clear();
    const targetAction = overrides?.action || "core";
    const riderDownload = targetAction === 'download_rider_sources';
    const shangyiDownload = targetAction === 'download_shangyi_employees';
    const sourceDownload = riderDownload || shangyiDownload;
    setRunningTask(targetAction);
    setProgress(0, targetAction);
    setProgressText(shangyiDownload ? '正在下载商翼员工原始资料' : riderDownload ? '正在下载骑手原始资料' : targetAction === "core" ? "正在校验模板与核算资料" : "正在启动核算", targetAction);

    const initText = shangyiDownload ? '正在下载商翼全部员工原始资料，未执行核算' : riderDownload ? '>>> 正在下载三份骑手原始资料，未执行核算' : targetAction === "core"
      ? ">>> 正在准备兼职核算资料"
      : ">>> 正在启动核算";
    seenLogs.current.add(initText);
    setLogs([{ text: initText, level: "SYSTEM" }], targetAction);

    const wid = getWorkspaceId();
    if (!sourceDownload) {
      try {
        localStorage.removeItem(`deduction_config_v5_${wid}`);
      } catch(e) {}
    }
    let effectiveConfig = { ...appConfig, taskQueue: taskQueue.map(t => t.id), ...overrides, action: targetAction };
    if (targetAction === 'core') effectiveConfig.payrollPreparationId = overrides?.payrollPreparationId || '';

    // Check if sourcePath is invalid or placeholder
    if (!effectiveConfig.payrollPreparationId && !shangyiDownload && (
      !effectiveConfig.sourcePath ||
      ["/mock/data", "./data", "."].includes(effectiveConfig.sourcePath.trim())
    )) {
      try {
        const smartResp = await fetchWithAuth(`/api/dialog/smart_source`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
        const ct = smartResp.headers.get("content-type");
        if (!smartResp.ok || !ct || !ct.includes("application/json")) throw new Error("Smart source failed");
        const smartData = await smartResp.json();

        if (smartData.smart && smartData.path) {
          effectiveConfig.sourcePath = smartData.path;
          setAppConfig((prev) => ({ ...prev, sourcePath: smartData.path }));
          appendLog(
            `[SYS] 检测到系统高速缓存，自动建立数据源软链接: ${smartData.path}`,
            "INFO",
            targetAction
          );
        } else {
          showToast("必须先选择干活灶台 (有效的数据目录) 才能执行！", "warn");
          appendLog(
            `[ERROR] 核心数据槽位 (干活灶台) 未挂载，拒绝执行！`,
            "ERROR",
            targetAction
          );
          setRunningTask(null);
          return;
        }
      } catch (err) {
        showToast("无法校验干活灶台目录", "error");
        appendLog(`[ERROR] 目录校验失败: ${err}`, "ERROR", targetAction);
        setRunningTask(null);
        return;
      }
    }

    appendLog(`正在连接核算服务`, "INFO", targetAction);

    try {
      const response = await fetchWithAuth("/api/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          ...effectiveConfig,
          theme: {
            msg_start: [
              "正在启动薪资核算流程...",
              "正在校验数据源...",
            ],
            msg_awake: [
              "数据处理模块就绪。",
            ],
            msg_empty: [
              "当前工作区未检测到待处理文件。",
            ],
            msg_process: [
              "开始处理文件：{wb_name}",
              "正在计算薪资明细：{wb_name}",
            ],
            msg_success: [
              "✅ 处理成功：{wb_name}",
            ],
            msg_final: [
              "提示：检测到数据异常: {result_msg}",
            ],
            msg_end: [
              "薪资核算完成。",
            ],
          },
        }),
      });

      if (!response.ok) {
         let errMsg = "请求失败";
         try {
             const ct = response.headers.get("content-type");
             if (ct && ct.includes("application/json")) {
                 const errData = await response.json();
                 errMsg = errData.error || (typeof errData.detail === 'string' ? errData.detail : `请求参数或接口异常 (${response.status})`);
             } else {
                 errMsg = `服务器异常 (${response.status})`;
             }
         } catch (e) {}
         throw new Error(errMsg);
      }

      if (!response.body) throw new Error("服务器无响应数据流");

      const reader = response.body.getReader();
      const decoder = new TextDecoder("utf-8");
      let buffer = "";

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;

        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split("\n");
        buffer = lines.pop() || "";

        for (const line of lines) {
          if (line.startsWith("data: ")) {
            try {
              const payload = line.substring(6).trim();
              if (!payload) continue;
              const data = JSON.parse(payload);

              if (data.type === 'payroll_stage') { setProgressText(data.text || '正在处理核算资料', targetAction); continue; }
              if (data.type === 'payroll_preparation') {
                setPayrollPreparation(data.preparation);
                try { localStorage.setItem(`payroll_preparation_${workspaceId}`, data.preparation.id); } catch {}
                continue;
              }
              if (data.type === "fengshen_auth") {
                setFengshenAuthEvent(data.status);
                if (data.status.state === 'login_required') setProgressText('等待风神登录验证', targetAction);
                continue;
              }
              if (data.type === "missing_city") {
                setMissingCityTeams(data.teams);
                setMissingCityUuid(data.uuid);
                const initialMap: Record<string, string> = {};
                data.teams.forEach((t: string) => initialMap[t] = "");
                setMissingCityMap(initialMap);
                appendLog(`发现 ${data.teams.length} 个未匹配城市，等待输入...`, "WARN");
                continue;
              }
              if (data.type === "log") {
                if (data.msg.includes("!!CITY!!")) {
                  const parts = data.msg.split("!!CITY!!");
                  appendLog(parts[0], data.level, targetAction);
                  setAppConfig((prev) => ({ ...prev, city: parts[1] }));
                } else {
                  appendLog(data.msg, data.level, targetAction);
                  if (data.msg.includes("开始执行子任务")) {
                    const match = data.msg.match(/开始执行子任务 \[.*?\]: (.*)/);
                    if (match && match[1] && targetAction === "core") {
                      setTaskQueue(prev => prev.map(t => t.id === match[1] ? { ...t, status: 'running' } : t));
                    }
                  } else if (data.msg.includes("执行成功") && data.msg.includes("子任务")) {
                    const match = data.msg.match(/子任务 (.*?) 执行成功(?: \| OUT:(.*))?/);
                    if (match && match[1] && targetAction === "core") {
                      const outPath = match[2] ? match[2].trim() : undefined;
                      setTaskQueue(prev => prev.map(t => t.id === match[1] ? { ...t, status: 'completed', outPath, mtime: Date.now() / 1000 } : t));
                    }
                  } else if (data.msg.includes("执行失败") && data.msg.includes("子任务")) {
                    const match = data.msg.match(/子任务 (.*) 执行失败/);
                    if (match && match[1] && targetAction === "core") {
                      setTaskQueue(prev => prev.map(t => t.id === match[1] ? { ...t, status: 'error' } : t));
                    }
                  }
                }
              } else if (data.type === "progress") {
                setProgress(Math.floor(data.value * 100), targetAction);
                if (data.text) setProgressText(data.text, targetAction);
              } else if (data.type === "prompt") {
                setActivePrompt({ uuid: data.uuid, title: data.title, message: data.message });
              } else if (data.type === "finish") {
                setRunningTask(null);
                if (data.status === 'paused') {
                  setProgressText(data.result_msg || '等待处理核算资料', targetAction);
                  appendLog(data.result_msg || '等待处理核算资料', 'WARN', targetAction);
                  continue;
                }
                setLastRunResult({
                  action: targetAction,
                  status: data.status === 'success' ? 'success' : 'error',
                  resultMsg: data.result_msg || '',
                  outPath: data.out_file || undefined,
                  finishedAt: Date.now(),
                  stats: data.stats || undefined,
                  review: data.review_summary || undefined,
                });
                if (targetAction === 'core' && data.status === 'success') {
                  setPayrollPreparation(previous => previous ? {...previous, status: 'calculated', result: { ...previous.result, output: data.out_file || '', input_hashes_verified: true, review_summary: data.review_summary || previous.result?.review_summary }} : previous);
                }
                if (data.status === "error") {
                  setProgressText(
                    `执行失败: ${data.result_msg}`,
                    targetAction
                  );
                  appendLog(`[ERROR] 执行失败: ${data.result_msg}`, "ERROR", targetAction);
                } else {
                  setProgress(100, targetAction);
                  setProgressText(
                    data.result_msg || "系统休眠中...",
                    targetAction
                  );
                }

                if (data.status === "success") {
                  setProgress(100, targetAction);
                  appendLog(`>>> 🎉 任务完成！`, "SUCCESS", targetAction);
                  if (data.out_file) {
                    if (targetAction === "core") {
                      setLastOutputFolder(data.out_file);
                      try { localStorage.setItem(`lastOutputFolder_${workspaceId}`, data.out_file); } catch {}
                    } else if (riderDownload) {
                      setLastRiderSourcesOutput(data.out_file);
                    } else if (shangyiDownload) {
                      setLastShangyiOutput(data.out_file);
                    }
                    appendLog(sourceDownload ? `原始资料及校验清单已保存至: ${data.out_file}` : `>>> 📦 生成的工作薄已保存至: ${data.out_file}，请点击【导出列表】查看下载`, "SUCCESS", targetAction);
                  }
                  appendLog(
                    `>>> 薪资计算与对账结果已成功生成。`,
                    "INFO",
                    targetAction
                  );
                  showToast("任务圆满完成!", "success");
                } else {
                  appendLog(
                    `[引擎断开] ${data.result_msg || "发生未知错误"}`,
                    "ERROR",
                    targetAction
                  );
                  showToast(
                    `发生异常: ${data.result_msg || "未知错误"}`,
                    "error",
                  );
                }
              }
            } catch (e) {
              // Ignore malformed JSON chunks from raw console prints
            }
          }
        }
      }
    } catch (err) {
      appendLog(
        `[ERROR] 本地后端服务未响应，请确保通过 node server.ts 正常启动！: ${String(err)}`,
        "ERROR",
        targetAction
      );
      showToast("无法连接运算引擎", "error");
      setRunningTask(null);
      setLastRunResult({
        action: targetAction,
        status: 'error',
        resultMsg: String(err),
        finishedAt: Date.now(),
      });
    } finally {
      // A disconnected event stream does not stop the durable server task.
      // Release the browser busy state so manifest polling can reconnect.
      if (executionSequence.current === executionId) setRunningTask(null);
    }
  };

  return (
    <div className="workbench-app">
      <div
        className={`wb-shell wbx-shell ${sidebarIsCollapsed ? 'has-collapsed-sidebar' : ''}`}
        data-sidebar={sidebarIsCollapsed ? 'collapsed' : 'expanded'}
        data-collapsed={sidebarIsCollapsed ? 'true' : 'false'}
        data-mobile-open={mobileNavOpen ? 'true' : 'false'}
      >
        {mobileNavOpen && (
          <button
            type="button"
            className="wbx-scrim"
            aria-label="关闭导航抽屉"
            onClick={() => setMobileNavOpen(false)}
          />
        )}
        <DualRailSidebar
          workspaceView={workspaceView}
          taskKind={taskKind}
          downloadPlatform={downloadPlatform}
          activeReportId={activeReportId}
          payrollSubView={payrollSubView}
          collapsed={sidebarIsCollapsed}
          isDrawerMode={isDrawerMode}
          taskFormLocked={taskFormLocked}
          platformStatuses={platformStatuses}
          activeDownloadCount={activeDownloadCount}
          payrollBadge={getPayrollSidebarBadge(payrollPreparation?.status, isRunning)}
          totalActiveCount={activeDownloadCount + (isRunning ? 1 : 0)}
          taskAttentionCount={taskAttentionCount}
          onExecuteAction={executeShellAction}
          onToggleCollapse={toggleSidebarCollapsed}
          onCloseMobile={() => setMobileNavOpen(false)}
          onOpenPlatformDock={() => setDockOpen(true)}
          permissions={currentUser.permissions}
          isAdmin={isAdmin}
        />
        <div className="wb-viewport wbx-workspace">
          {(() => {
            const breadcrumbModel = getBreadcrumbModel(
              {
                workspaceView,
                taskKind,
                downloadPlatform,
                payrollSubView,
                reportId: activeReportId,
              },
              globalConfig,
              isAdmin,
            );
            const errorLogCount = logs.filter(entry => entry.level === 'ERROR').length;
            const totalActiveCount =
              activeDownloadCount + (isRunning ? 1 : 0);

            return (
              <header className="wb-header wbx-header">
                <div className="wb-brand wbx-header__lead">
                  <button
                    type="button"
                    className="wbx-burger"
                    aria-label={mobileNavOpen ? '收起导航' : '展开导航'}
                    aria-expanded={mobileNavOpen}
                    onClick={() => setMobileNavOpen(value => !value)}
                  >
                    <Menu size={17} />
                  </button>

                  <HeaderBreadcrumb
                    model={breadcrumbModel}
                    disabled={taskFormLocked}
                    platformStatuses={platformStatuses}
                    isRunning={isRunning}
                    progress={progress}
                    progressText={progressText}
                    activeDownloadCount={activeDownloadCount}
                    errorLogCount={errorLogCount}
                    onOpenLogDrawer={() => setLogDrawerOpen(true)}
                    onSelect={executeShellAction}
                    onOpenPlatformAuth={plat => {
                      if (plat === 'fengshen') {
                        setFengshenLoginRequest(value => value + 1);
                      } else {
                        window.dispatchEvent(
                          new CustomEvent('workbench:connections', { detail: plat }),
                        );
                      }
                    }}
                  />
                </div>

                <div
                  className="wb-header-actions wbx-header__tools"
                  role="group"
                  aria-label="主题切换与空间账户"
                >
                  <HeaderThemeSwitcher
                    preference={themePreference}
                    resolvedTheme={resolvedTheme}
                    onSelect={onSelectTheme}
                  />

                  <HeaderAccountBar
                    user={currentUser}
                    workspaces={session.workspaces}
                    hostMachine={session.host_machine}
                    hostAutoLogin={session.host_auto_login}
                    canSwitchToHost={session.can_switch_to_host}
                    onSwitchWorkspace={async targetWid => {
                      try {
                        const updated = await switchInspectWorkspace(targetWid);
                        try {
                          sessionStorage.removeItem('wb_platform_auth_cache_v1');
                          sessionStorage.removeItem('payroll_queue_focus_id');
                        } catch {}
                        onSessionUpdate(updated);
                        showToast(
                          targetWid
                            ? `已切换至巡检空间：${updated.user?.inspect_target?.display_name || targetWid}`
                            : '已返回管理员主空间',
                          'info',
                        );
                      } catch (err) {
                        showToast(err instanceof Error ? err.message : '切换空间失败', 'error');
                      }
                    }}
                    onSwitchAccount={async payload => {
                      const updated = await loginWorkspaceAccount(payload);
                      try {
                        sessionStorage.removeItem('wb_platform_auth_cache_v1');
                        sessionStorage.removeItem('payroll_queue_focus_id');
                      } catch {}
                      onSessionUpdate(updated);
                      showToast(
                        `已切换至账号：${updated.user?.display_name || payload.username}`,
                        'success',
                      );
                    }}
                    onSwitchToHost={async () => {
                      const updated = await switchToHostAdmin();
                      try {
                        sessionStorage.removeItem('wb_platform_auth_cache_v1');
                        sessionStorage.removeItem('payroll_queue_focus_id');
                      } catch {}
                      onSessionUpdate(updated);
                      showToast('已一键切回主机管理员身份', 'success');
                    }}
                    onLogout={async () => {
                      try {
                        sessionStorage.removeItem('wb_platform_auth_cache_v1');
                        sessionStorage.removeItem('payroll_queue_focus_id');
                      } catch {}
                      await logoutWorkspaceAccount();
                      await onRefreshSession();
                    }}
                    onToast={(msg, type) => showToast(msg, type || 'info')}
                  />
                </div>
              </header>
            );
          })()}
          <main ref={mainScrollRef} className="wb-main wbx-main">
            <div className="wbx-page">
            <WorkspaceInspectBanner
              user={currentUser}
              workspaces={session.workspaces}
              onSwitchWorkspace={targetWid => {
                void switchInspectWorkspace(targetWid)
                  .then(updated => {
                    try {
                      sessionStorage.removeItem('wb_platform_auth_cache_v1');
                      sessionStorage.removeItem('payroll_queue_focus_id');
                    } catch {}
                    onSessionUpdate(updated);
                    showToast(
                      targetWid
                        ? `已切换至巡检空间：${updated.user?.inspect_target?.display_name || targetWid}`
                        : '已返回管理员主空间',
                      'info',
                    );
                  })
                  .catch(err => {
                    showToast(err instanceof Error ? err.message : '切换空间失败', 'error');
                  });
              }}
              onExitInspect={() => {
                void switchInspectWorkspace('').then(updated => {
                  try {
                    sessionStorage.removeItem('wb_platform_auth_cache_v1');
                    sessionStorage.removeItem('payroll_queue_focus_id');
                  } catch {}
                  onSessionUpdate(updated);
                  showToast('已退出巡检，返回管理员主空间', 'info');
                });
              }}
            />
            {missingCityTeams.length > 0 && (
              <section className="mb-4 rounded-xl border border-[var(--wbx-warn-border)] bg-[var(--wbx-warn-soft)] p-4 shadow-xs" role="alert" aria-label="未匹配城市团队警告">
                <div className="flex items-center justify-between mb-2">
                  <div className="flex items-center gap-2">
                    <span className="text-[var(--wbx-warn)] font-bold text-base">⚠️</span>
                    <h3 className="text-sm font-bold text-[var(--wbx-text)]">发现未匹配城市团队</h3>
                  </div>
                  <button 
                    onClick={handleCancelMissingCities}
                    className="p-1 rounded-lg hover:bg-[var(--wbx-warn-soft)] text-[var(--wbx-text-muted)] text-xs"
                    title="取消并关闭"
                  >
                    <X className="w-4 h-4" />
                  </button>
                </div>
                
                <p className="text-xs mb-3 text-[var(--wbx-text-secondary)]">
                  检测到以下团队在配置文件中没有对应的城市映射，请手动指定其归属城市以继续核算流程：
                </p>
                <p className="wb-muted">{directoryMessage}</p>
                <button type="button" className="wb-button" onClick={()=>window.dispatchEvent(new CustomEvent('workbench:refresh-city-directory'))}>刷新城市目录</button>

                <div className="flex flex-col gap-2 max-h-48 overflow-y-auto custom-scrollbar pr-1 mb-3">
                  {missingCityTeams.map((team) => (
                    <div key={team} className="p-2.5 rounded-lg border flex flex-col sm:flex-row sm:items-center justify-between gap-2 bg-[var(--wbx-surface)] border-[var(--wbx-warn-border)]">
                      <span className="text-xs font-medium break-all text-[var(--wbx-text)]">
                        {team}
                      </span>
                      
                      <select
                        value={missingCityMap[team] || ""}
                        onChange={(e) => {
                          setMissingCityMap(prev => ({
                            ...prev,
                            [team]: e.target.value
                          }));
                        }}
                        className="text-xs rounded-md border px-2.5 py-1.5 focus:outline-none focus:ring-2 focus:ring-sky-700 max-w-full sm:max-w-[200px] border-[var(--wbx-border-strong)] bg-[var(--wbx-surface)] text-[var(--wbx-text)]"
                      >
                        <option value="">-- 请选择城市 --</option>
                        {directoryCities.map((city) => (
                          <option key={city} value={city}>
                            {city} · {stationCountText(appStationDirectory.data,city)}
                          </option>
                        ))}
                      </select>
                    </div>
                  ))}
                </div>

                <div className="flex justify-end gap-2 pt-2 border-t border-[var(--wbx-warn-border)]">
                  <button
                    onClick={handleCancelMissingCities}
                    className="px-3 py-1.5 text-xs font-medium rounded-lg text-[var(--wbx-text-secondary)] bg-[var(--wbx-surface)] border border-[var(--wbx-border-strong)] hover:bg-[var(--wbx-surface-hover)]"
                  >
                    取消
                  </button>
                  <button
                    onClick={handleSaveMissingCities}
                    disabled={missingCityTeams.some(team => !missingCityMap[team])}
                    className={`px-3 py-1.5 text-xs font-semibold rounded-lg ${
                      missingCityTeams.some(team => !missingCityMap[team])
                        ? 'opacity-50 cursor-not-allowed bg-[var(--wbx-surface-muted)] text-[var(--wbx-text-subtle)]'
                        : 'bg-[var(--wbx-primary-solid)] hover:bg-[var(--wbx-primary-solid-hover)] text-white'
                    }`}
                  >
                    确认并继续执行
                  </button>
                </div>
              </section>
            )}

            <Suspense fallback={<div className="p-6 text-sm text-[var(--wbx-text-muted)]">正在加载页面模块…</div>}>
            {(() => {
              const downloadCenterHidden =
                workspaceView === 'pickup' ||
                workspaceView === 'accounts' ||
                workspaceView === 'platform-auth' ||
                workspaceView === 'scheduled-tasks' ||
                (workspaceView === 'create' &&
                  ((taskKind === 'download' && !canCollection) ||
                    taskKind === 'generate')) ||
                (workspaceView !== 'history' && taskKind === 'payroll');
              const downloadCenterActive = !downloadCenterHidden;
              return (
                <section
                  className="wbx-route-stage"
                  hidden={downloadCenterHidden}
                  aria-hidden={downloadCenterHidden || undefined}
                  aria-label="任务下载"
                >
                  <KeepAliveStage active={downloadCenterActive}>
                    <FengshenDownloadCenter
                      apiFetch={fetchWithAuth}
                      workspaceId={workspaceId}
                      navigation={downloadNavigation}
                      isVisible={downloadCenterActive}
                      embedded
                      hideNavigation
                      taskKind={taskKind === 'generate' ? 'generate' : 'download'}
                      platform={downloadPlatform}
                      activeReportId={activeReportId}
                      recordModule={undefined}
                      onSelectPlatform={(nextPlatform) => {
                        setDownloadPlatform(nextPlatform);
                        try { localStorage.setItem('workbench_download_platform', nextPlatform); } catch {}
                      }}
                      onSelectReport={(nextReportId) => {
                        setActiveReportId(nextReportId);
                        try { localStorage.setItem('workbench_active_report_id', nextReportId); } catch {}
                      }}
                      onTaskKindChange={(nextKind) => setTaskKind(nextKind)}
                      onViewChange={setWorkspaceView}
                      onFormLock={setTaskFormLocked}
                      onNavigateGenerate={handleNavigateGenerate}
                      prefill={downloadPrefill}
                      onActiveCountChange={setActiveDownloadCount}
                      onOpenFengshenLogin={() => setFengshenLoginRequest(value => value + 1)}
                      onNavigatePayroll={() => {
                        setTaskKind('payroll');
                        setPayrollSubView('batches');
                        navigateWorkspace('create');
                      }}
                      fengshenAuthStatus={fengshenAuthStatus}
                      onAccountChange={setDownloadAccountId}
                      autoJumpTaskCenter={autoJumpTaskCenter}
                      onAutoJumpTaskCenterChange={handleToggleAutoJumpTaskCenter}
                      focusTaskId={taskFocusRecordId}
                      onFocusTaskHandled={() => setTaskFocusRecordId('')}
                      highlightTaskId={taskHighlightId}
                      onHighlightHandled={() => setTaskHighlightId('')}
                      returnTarget={taskReturnTarget}
                      onReturnSource={
                        taskReturnTarget
                          ? () => {
                              const target = taskReturnTarget;
                              setTaskReturnTarget(null);
                              executeShellAction(target.action);
                            }
                          : undefined
                      }
                      onTaskSubmitted={handleTaskSubmitted}
                    />
                  </KeepAliveStage>
                </section>
              );
            })()}
            {/* 蓝橙查询独立视图（骑手档案 / 价格档案 / 超期提审 / 任务价格） */}
            <section
              className="wbx-route-stage"
              aria-label="蓝橙查询"
              hidden={!(workspaceView === 'create' && taskKind === 'generate' && canReports)}
              aria-hidden={!(workspaceView === 'create' && taskKind === 'generate' && canReports) || undefined}
            >
              {mountedPanels.riderArchive && (
                <div
                  className="wbx-route-stage"
                  hidden={activeReportId !== 'rider_archive'}
                  aria-hidden={activeReportId !== 'rider_archive' || undefined}
                >
                  <KeepAliveStage
                    active={workspaceView === 'create' && taskKind === 'generate' && activeReportId === 'rider_archive'}
                  >
                    <RiderArchiveQueryPanel
                      apiFetch={fetchWithAuth}
                      active={workspaceView === 'create' && taskKind === 'generate' && activeReportId === 'rider_archive'}
                    />
                  </KeepAliveStage>
                </div>
              )}
              {mountedPanels.priceArchive && (
                <div
                  className="wbx-route-stage"
                  hidden={activeReportId !== 'price_archive'}
                  aria-hidden={activeReportId !== 'price_archive' || undefined}
                >
                  <KeepAliveStage
                    active={workspaceView === 'create' && taskKind === 'generate' && activeReportId === 'price_archive'}
                  >
                    <PriceArchivePanel
                      apiFetch={fetchWithAuth}
                      active={workspaceView === 'create' && taskKind === 'generate' && activeReportId === 'price_archive'}
                    />
                  </KeepAliveStage>
                </div>
              )}
              {mountedPanels.overdue && (
                <div
                  className="wbx-route-stage"
                  hidden={activeReportId !== 'overdue_review'}
                  aria-hidden={activeReportId !== 'overdue_review' || undefined}
                >
                  <KeepAliveStage
                    active={workspaceView === 'create' && taskKind === 'generate' && activeReportId === 'overdue_review'}
                  >
                    <OverdueReviewPanel
                      apiFetch={fetchWithAuth}
                      active={workspaceView === 'create' && taskKind === 'generate' && activeReportId === 'overdue_review'}
                    />
                  </KeepAliveStage>
                </div>
              )}
              {mountedPanels.priceTask && (
                <div
                  className="wbx-route-stage"
                  hidden={activeReportId !== 'price_task'}
                  aria-hidden={activeReportId !== 'price_task' || undefined}
                >
                  <KeepAliveStage
                    active={workspaceView === 'create' && taskKind === 'generate' && activeReportId === 'price_task'}
                  >
                    <PriceTaskPanel
                      apiFetch={fetchWithAuth}
                      active={workspaceView === 'create' && taskKind === 'generate' && activeReportId === 'price_task'}
                    />
                  </KeepAliveStage>
                </div>
              )}
              {mountedPanels.penaltyDetail && (
                <div
                  className="wbx-route-stage"
                  hidden={activeReportId !== 'penalty_detail'}
                  aria-hidden={activeReportId !== 'penalty_detail' || undefined}
                >
                  <KeepAliveStage
                    active={workspaceView === 'create' && taskKind === 'generate' && activeReportId === 'penalty_detail'}
                  >
                    <LighthousePenaltyQueryPanel
                      apiFetch={fetchWithAuth}
                      active={workspaceView === 'create' && taskKind === 'generate' && activeReportId === 'penalty_detail'}
                    />
                  </KeepAliveStage>
                </div>
              )}
            </section>
            {mountedPanels.pickup && (
              <section
                className="wbx-route-stage"
                hidden={workspaceView !== 'pickup'}
                aria-hidden={workspaceView !== 'pickup' || undefined}
                aria-label="文件领取"
              >
                <KeepAliveStage active={workspaceView === 'pickup'}>
                  <FilePickup apiFetch={fetchWithAuth} />
                </KeepAliveStage>
              </section>
            )}
            <section
              className="wbx-route-stage"
              hidden={workspaceView !== 'platform-auth'}
              aria-hidden={workspaceView !== 'platform-auth' || undefined}
              aria-label="平台授权与系统账户中心"
            >
              <KeepAliveStage
                active={workspaceView === 'platform-auth'}
                watchKey={fengshenAuthStatus?.state || ''}
              >
                <PlatformAuthCenterPage
                  apiFetch={fetchWithAuth}
                  active={workspaceView === 'platform-auth'}
                  fengshenStatus={fengshenAuthStatus}
                  onOpenFengshen={() => setFengshenLoginRequest(value => value + 1)}
                  onNavigateToSelf={() => {
                    if (workspaceView !== 'platform-auth') {
                      preflightReturnViewRef.current = workspaceView;
                    }
                    navigateWorkspace('platform-auth');
                  }}
                  onReturnPrevious={() => {
                    navigateWorkspace(preflightReturnViewRef.current || 'create');
                  }}
                  isAdmin={currentUser.role === 'admin'}
                  canManageSharedAuth={canManageSharedAuth}
                  onToast={(msg, type) => showToast(msg, type || 'info')}
                />
              </KeepAliveStage>
            </section>
            {mountedPanels.scheduledTasks && (
              <section
                className="wbx-route-stage"
                hidden={workspaceView !== 'scheduled-tasks'}
                aria-hidden={workspaceView !== 'scheduled-tasks' || undefined}
                aria-label="定时任务与月度历史备份"
              >
                <KeepAliveStage active={workspaceView === 'scheduled-tasks'}>
                  <ScheduledTasksPage
                    apiFetch={fetchWithAuth}
                    active={workspaceView === 'scheduled-tasks'}
                    isAdmin={currentUser.role === 'admin'}
                    onNavigateHistory={() => navigateWorkspace('history')}
                    onToast={(msg, type) => showToast(msg, type || 'info')}
                  />
                </KeepAliveStage>
              </section>
            )}
            {mountedPanels.accounts && isAdmin && (
              <section
                className="wbx-route-stage"
                hidden={workspaceView !== 'accounts'}
                aria-hidden={workspaceView !== 'accounts' || undefined}
                aria-label="权限分配"
              >
                <KeepAliveStage active={workspaceView === 'accounts'}>
                  <AccountManagementPage
                    currentUserId={currentUser.id}
                    onAccountsChanged={nextWorkspaces => {
                      onSessionUpdate(prev =>
                        prev ? { ...prev, workspaces: nextWorkspaces } : prev,
                      );
                    }}
                    onToast={(msg, type) => showToast(msg, type || 'info')}
                  />
                </KeepAliveStage>
              </section>
            )}
            {workspaceView === 'create' &&
              ((taskKind === 'download' && !canCollection) ||
                (taskKind === 'generate' && !canReports) ||
                (taskKind === 'payroll' && !canPayroll)) && (
                <section className="wbx-route-stage" aria-label="模块权限引导">
                  <NoModuleAccessNotice
                    displayName={currentUser.display_name}
                    onOpenHistory={() => navigateWorkspace('history')}
                    onOpenPickup={() => navigateWorkspace('pickup')}
                  />
                </section>
              )}
            <section
              className="wbx-route-stage"
              hidden={workspaceView !== 'create' || taskKind !== 'payroll' || !canPayroll}
              aria-hidden={workspaceView !== 'create' || taskKind !== 'payroll' || !canPayroll || undefined}
              aria-label="兼职薪资核算"
            >
              {mountedPanels.batches && (
                <div
                  className="wbx-route-stage"
                  hidden={payrollSubView !== 'batches'}
                  aria-hidden={payrollSubView !== 'batches' || undefined}
                >
                  <KeepAliveStage
                    active={workspaceView === 'create' && taskKind === 'payroll' && payrollSubView === 'batches'}
                  >
                    <CorePage
                      active={workspaceView === 'create' && taskKind === 'payroll' && payrollSubView === 'batches'}
                      onOpenDeductions={(defaultOnly = false) => { setDeductionDefaultOnly(defaultOnly); setPayrollSubView('deductions'); }}
                      onOpenConnections={() => window.dispatchEvent(new CustomEvent('workbench:connections'))}
                      onNavigateDownloadCenter={() => { setTaskKind('download'); navigateWorkspace('create'); }}
                      onNavigateTaskCenter={() => navigateWorkspace('history')}
                      deductionVersion={deductionVersion}
                      appTheme={appTheme}
                      config={{...appConfig,cities:directoryCities}}
                      onConfigChange={(patch) => setAppConfig(prev => ({ ...prev, ...patch }))}
                      runningTask={runningTask}
                      isRiderSourceUploading={isRiderSourceUploading}
                      progress={progress}
                      progressText={progressText}
                      logs={logs}
                      taskQueue={taskQueue}
                      payrollPreparation={payrollPreparation}
                      resumeVersion={payrollResumeVersion}
                      onPreparationChange={setPayrollPreparation}
                      apiFetch={fetchWithAuth}
                      uploadExtracted={(file) => uploadExtractedFilesAndGetPath([{ file, relativePath: file.name }], true)}
                      onRun={(overrides) => void handleRun(overrides)}
                      onUploadFiles={uploadFilesAndExecute}
                      onDownloadRiderSources={downloadRiderSources}
                      onDownloadShangyi={() => void handleRun({ action: 'download_shangyi_employees', sourcePath: '' })}
                      onOpenShangyi={lastShangyiOutput ? () => {
                        triggerUrlDownload(`/api/download?path=${encodeURIComponent(lastShangyiOutput)}&workspace_id=${encodeURIComponent(getWorkspaceId())}`);
                      } : undefined}
                      onOpenRiderSources={lastRiderSourcesOutput ? () => {
                        triggerUrlDownload(`/api/download?path=${encodeURIComponent(lastRiderSourcesOutput)}&workspace_id=${encodeURIComponent(getWorkspaceId())}`);
                      } : undefined}
                      onOpenFengshenLogin={() => setFengshenLoginRequest(value => value + 1)}
                      fengshenAuthStatus={fengshenAuthStatus}
                      lastOutputFolder={lastOutputFolder}
                      lastRunResult={lastRunResult}
                      workspaceId={getWorkspaceId()}
                    />
                  </KeepAliveStage>
                </div>
              )}

              {mountedPanels.fulltime && (
                <div
                  className="wbx-route-stage"
                  hidden={payrollSubView !== 'fulltime'}
                  aria-hidden={payrollSubView !== 'fulltime' || undefined}
                >
                  <KeepAliveStage
                    active={workspaceView === 'create' && taskKind === 'payroll' && payrollSubView === 'fulltime'}
                  >
                    <FulltimePayrollWorkbench
                      apiFetch={fetchWithAuth}
                      active={workspaceView === 'create' && taskKind === 'payroll' && payrollSubView === 'fulltime'}
                    />
                  </KeepAliveStage>
                </div>
              )}

              {mountedPanels.deductions && (
                <div
                  className="wbx-route-stage"
                  hidden={payrollSubView !== 'deductions'}
                  aria-hidden={payrollSubView !== 'deductions' || undefined}
                >
                  <KeepAliveStage
                    active={workspaceView === 'create' && taskKind === 'payroll' && payrollSubView === 'deductions'}
                  >
                    <StationDeductionManager
                      inline
                      platform={(!deductionDefaultOnly && payrollPreparation ? payrollPreparation.mode : appConfig.payrollSourceMode) === 'xiaoxiang' ? 'xiaoxiang' : 'fengshen'}
                      apiFetch={fetchWithAuth}
                      onClose={() => setPayrollSubView('batches')}
                      onSaved={() => setDeductionVersion(value => value + 1)}
                    />
                  </KeepAliveStage>
                </div>
              )}

              {mountedPanels.templates && (
                <div
                  className="wbx-route-stage"
                  hidden={payrollSubView !== 'templates'}
                  aria-hidden={payrollSubView !== 'templates' || undefined}
                >
                  <KeepAliveStage
                    active={workspaceView === 'create' && taskKind === 'payroll' && payrollSubView === 'templates'}
                  >
                    <SystemTemplatesPanel
                      apiFetch={fetchWithAuth}
                      onNavigatePayroll={() => setPayrollSubView('batches')}
                      onQuickUpload={files => {
                        setPayrollSubView('batches');
                        void uploadFilesAndExecute(
                          files.map(file => ({ file, relativePath: file.name })),
                        );
                      }}
                    />
                  </KeepAliveStage>
                </div>
              )}
            </section>
            </Suspense>
            </div>
          </main>
        </div>
      </div>
      {logDrawerOpen && (
        <WorkbenchDrawer
          title="引擎运行日志终端"
          bodyClassName="wbx-drawer__body--flush"
          onClose={() => setLogDrawerOpen(false)}
        >
          <Suspense fallback={<div className="p-4 text-xs text-[var(--wbx-text-muted)]">正在加载日志终端…</div>}>
            <TerminalPanel
              logs={logs}
              progress={progress}
              progressText={progressText}
              isRunning={isRunning}
              showFooterProgress
              embeddedInDrawer
              onClear={() => setLogs([], 'core')}
            />
          </Suspense>
        </WorkbenchDrawer>
      )}

      {cmdkOpen && (
        <Suspense fallback={null}>
          <CommandPaletteModal
            open={cmdkOpen}
            commands={buildShellCommands(
              {
                workspaceView,
                taskKind,
                downloadPlatform,
                payrollSubView,
                reportId: activeReportId,
              },
              {
                sidebarCollapsed: sidebarIsCollapsed,
                isAdmin,
                permissions: currentUser.permissions,
                globalConfig,
              },
            )}
            onClose={() => setCmdkOpen(false)}
            onExecute={executeShellAction}
          />
        </Suspense>
      )}

      <UploadProgressOverlay status={uploadStatus} appTheme={appTheme} />
      <FengshenLoginModal
        workspaceId={workspaceId}
        downloadAccountId="shared"
        autoOpenEnabled={
          workspaceView === 'history' ||
          (workspaceView === 'create' && taskKind === 'download' && downloadPlatform === 'fengshen') ||
          isRunning
        }
        requestVersion={fengshenLoginRequest}
        eventStatus={fengshenAuthEvent}
        onStatus={setFengshenAuthStatus}
      />
      <BaizeAuthModal
        open={baizeAuthOpen}
        onClose={() => setBaizeAuthOpen(false)}
        apiFetch={fetchWithAuth}
      />

      
      <TaskStatusNotifier
        alerts={filterSuppressedTaskAlerts(taskAlerts, isFengshenExportAuthActive(fengshenAuthStatus))}
        onDismiss={key => {
          if (key.startsWith('auth:fengshen:export:')) {
            const challengeId = key.slice('auth:fengshen:export:'.length);
            if (challengeId) dismissedExportChallengeRef.current.add(challengeId);
          }
          setTaskAlerts(prev => prev.filter(item => item.key !== key));
        }}
        onOpenTask={alert =>
          alert.payrollBatchId
            ? openPayrollBatch(alert.payrollBatchId)
            : openTaskCenterFromCurrent({ focusId: alert.taskId })
        }
        onDownloadResult={alert => void handleDownloadAlertResult(alert)}
        onOpenDirectory={alert => void handleOpenAlertDirectory(alert)}
        onOpenAuth={system => {
          if (system === 'fengshen') {
            setFengshenLoginRequest(value => value + 1);
          } else if (system === 'baize') {
            setBaizeAuthOpen(true);
          } else {
            setDockOpen(true);
          }
        }}
        onVerifyInlineAuth={(alert, code) => handleVerifyInlineExportAuth(alert, code)}
        onResendInlineAuth={alert => handleResendInlineExportAuth(alert)}
      />

      {toastMsg && (
        <div className="fixed top-5 right-5 z-[9999] pointer-events-none transition-all animate-in fade-in slide-in-from-top-2">
          <div className={`pointer-events-auto px-4 py-3 rounded-xl border shadow-xl text-xs font-semibold flex items-center gap-2.5 ${
            toastMsg.type === 'error' ? 'bg-[var(--wbx-danger-soft)] border-[var(--wbx-danger-border)] text-rose-900' :
            toastMsg.type === 'warn' ? 'bg-[var(--wbx-warn-soft)] border-[var(--wbx-warn-border)] text-[var(--wbx-warn)]' :
            'bg-[var(--wbx-success-soft)] border-[var(--wbx-success-border)] text-emerald-900'
          }`}>
            <span>{toastMsg.type === 'error' ? '✕' : toastMsg.type === 'warn' ? '⚠' : '✓'}</span>
            <span>{toastMsg.text}</span>
            {toastMsg.actionLabel && toastMsg.onAction && (
              <button
                type="button"
                className="ml-1 px-2 py-0.5 rounded-md bg-[var(--wbx-surface)] border border-current/20 hover:bg-[var(--wbx-surface-hover)] text-[11px] font-semibold cursor-pointer"
                onClick={() => {
                  const act = toastMsg.onAction;
                  setToastMsg(null);
                  act?.();
                }}
              >
                {toastMsg.actionLabel}
              </button>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
