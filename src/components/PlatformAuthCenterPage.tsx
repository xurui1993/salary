// @ts-nocheck
import React, { useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  ArrowRightLeft,
  Building2,
  Check,
  Compass,
  Edit3,
  KeyRound,
  Layers,
  LogIn,
  LogOut,
  Plus,
  Radar,
  RefreshCw,
  Search,
  Trash2,
  UsersRound,
  X,
} from 'lucide-react';
import {
  AUTH_PREFLIGHT_CANCEL_EVENT as PREFLIGHT_CANCELLED_EVENT,
  AUTH_PREFLIGHT_EVENT as PREFLIGHT_EVENT,
  AUTH_PREFLIGHT_READY_EVENT as PREFLIGHT_RESOLVED_EVENT,
} from '../lib/authPreflight';
import { platformAuthRequest as fetchPlatformAuthJson } from '../lib/platformAuthApi';
import {
  PLATFORM_AUTH_REGISTRY,
  buildPlatformAuthCardViewModels,
  filterPlatformAuthCards,
  shouldCancelAuthOnModalClose,
  summarizePlatformAuthOverview,
  supportsMultiAccount,
  type BaizeAccountMeta,
  type PlatformAccountSlotViewModel,
  type PlatformAuthCardViewModel,
  type PlatformRawAuthStatus,
  type PlatformScopeFilter,
  type PlatformStateFilter,
} from '../lib/platformAuthCenter';
import type { ConnectionChipKey } from '../lib/platformCatalog';
import {
  isPlatformShared,
  setGlobalWorkbenchConfig,
  useGlobalWorkbenchConfig,
  type PlatformChannelKey,
} from '../lib/workbenchConfig';
import { fetchGlobalWorkbenchConfig } from '../lib/workspaceAuth';
import { isPlatformStatusRecordEqual } from '../lib/perfUtils';
import { SourceLoginPanel } from './SourceLoginPanel';
import { UnifiedPlatformAuthModal } from './UnifiedPlatformAuthModal';

const PLATFORM_ICONS: Record<ConnectionChipKey, React.ComponentType<{ className?: string; size?: number }>> = {
  fengshen: Compass,
  lanorange_mdr: Layers,
  baize: UsersRound,
  xiaoxiang: Radar,
};

const ACCENT_ICON_STYLES: Record<string, string> = {
  sky: 'bg-[var(--wbx-plat-fengshen-soft)] text-[var(--wbx-plat-fengshen)] ring-1 ring-inset ring-[var(--wbx-plat-fengshen-border)]',
  amber: 'bg-[var(--wbx-plat-lanorange-soft)] text-[var(--wbx-plat-lanorange)] ring-1 ring-inset ring-[var(--wbx-plat-lanorange-border)]',
  cyan: 'bg-[var(--wbx-plat-lanorange-soft)] text-[var(--wbx-plat-lanorange)] ring-1 ring-inset ring-[var(--wbx-plat-lanorange-border)]',
  emerald: 'bg-[var(--wbx-plat-payout-soft)] text-[var(--wbx-plat-payout)] ring-1 ring-inset ring-[var(--wbx-plat-payout-border)]',
  violet: 'bg-[var(--wbx-plat-xiaoxiang-soft)] text-[var(--wbx-plat-xiaoxiang)] ring-1 ring-inset ring-[var(--wbx-plat-xiaoxiang-border)]',
  indigo: 'bg-[var(--wbx-primary-soft)] text-[var(--wbx-primary)] ring-1 ring-inset ring-[var(--wbx-primary-border)]',
};

export interface PlatformAuthCenterPageProps {
  apiFetch: (url: string, init?: RequestInit) => Promise<Response>;
  active: boolean;
  fengshenStatus?: any;
  onOpenFengshen: () => void;
  onNavigateToSelf?: () => void;
  onReturnPrevious?: () => void;
  isAdmin?: boolean;
  canManageSharedAuth?: boolean;
  onToast?: (msg: string, type?: 'info' | 'success' | 'error' | 'warn') => void;
}

export function PlatformAuthCenterPage({
  apiFetch,
  active,
  fengshenStatus,
  onOpenFengshen,
  onNavigateToSelf,
  onReturnPrevious,
  isAdmin = false,
  canManageSharedAuth = false,
  onToast,
}: PlatformAuthCenterPageProps) {
  const globalConfig = useGlobalWorkbenchConfig();
  const globalConfigRef = useRef(globalConfig);
  globalConfigRef.current = globalConfig;
  const fetchRef = useRef(apiFetch);
  fetchRef.current = apiFetch;
  const onNavigateRef = useRef(onNavigateToSelf);
  onNavigateRef.current = onNavigateToSelf;
  const onReturnPreviousRef = useRef(onReturnPrevious);
  onReturnPreviousRef.current = onReturnPrevious;
  const onToastRef = useRef(onToast);
  onToastRef.current = onToast;

  const [statuses, setStatuses] = useState<Record<string, PlatformRawAuthStatus>>(() => {
    try {
      const raw = typeof sessionStorage !== 'undefined' ? sessionStorage.getItem('wb_platform_auth_cache_v1') : null;
      if (!raw) return {};
      const parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== 'object') return {};
      const hydrated: Record<string, PlatformRawAuthStatus> = {};
      for (const [k, v] of Object.entries(parsed)) {
        if (v && typeof v === 'object') {
          hydrated[k] = { ...(v as PlatformRawAuthStatus), busy: false, offline: false };
        }
      }
      return hydrated;
    } catch {
      return {};
    }
  });
  const [baizeAccount, setBaizeAccount] = useState<BaizeAccountMeta | null>(null);
  const [activeSessionKey, setActiveSessionKey] = useState<string>('');
  const [focusedPlatformKey, setFocusedPlatformKey] = useState<string>('');
  const [pendingActions, setPendingActions] = useState<Record<string, string>>({});
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [preflightItems, setPreflightItems] = useState<any[]>([]);
  const [searchQuery, setSearchQuery] = useState('');
  const [scopeFilter, setScopeFilter] = useState<PlatformScopeFilter>('all');
  const [stateFilter, setStateFilter] = useState<PlatformStateFilter>('all');
  const [lastInspectedAt, setLastInspectedAt] = useState<string>('');
  const [editingSlotKey, setEditingSlotKey] = useState<string>('');
  const [editingAliasValue, setEditingAliasValue] = useState<string>('');

  const locksRef = useRef(new Map<string, string>());
  const verifyControllersRef = useRef(new Map<string, AbortController>());
  const checkedVersionsRef = useRef(new Set<string>());
  const lastVersionRef = useRef<Record<string, string>>({});

  function abortBackgroundVerify(source: string) {
    const controller = verifyControllersRef.current.get(source);
    if (controller) {
      controller.abort();
      verifyControllersRef.current.delete(source);
    }
    if (locksRef.current.get(source) === 'verify') {
      locksRef.current.delete(source);
    }
  }

  function acquireLock(source: string, action: string) {
    const existing = locksRef.current.get(source);
    if (existing) {
      if (action !== 'verify' && existing === 'verify') {
        abortBackgroundVerify(source);
      } else {
        return false;
      }
    }
    locksRef.current.set(source, action);
    setPendingActions(prev => ({ ...prev, [source]: action }));
    if (action !== 'verify') {
      setErrors(prev => ({ ...prev, [source]: '' }));
    }
    return true;
  }

  function releaseLock(source: string, action?: string) {
    const existing = locksRef.current.get(source);
    if (action && existing && existing !== action) {
      return;
    }
    locksRef.current.delete(source);
    setPendingActions(prev => {
      if (action && prev[source] && prev[source] !== action) {
        return prev;
      }
      const next = { ...prev };
      delete next[source];
      return next;
    });
  }

  function updateStatus(source: string, nextStatus: any) {
    if (!nextStatus || typeof nextStatus !== 'object') return;
    const prevVersion = lastVersionRef.current[source];
    if (nextStatus.session_version) {
      lastVersionRef.current[source] = nextStatus.session_version;
    }
    setStatuses(prev => {
      const prevAccountsKey = JSON.stringify(prev[source]?.accounts || []);
      const nextAccountsKey = JSON.stringify(nextStatus.accounts || []);
      if (
        isPlatformStatusRecordEqual(prev[source], nextStatus) &&
        prevAccountsKey === nextAccountsKey &&
        prev[source]?.active_account_id === nextStatus.active_account_id &&
        prev[source]?.pending_new_account === nextStatus.pending_new_account
      ) {
        return prev;
      }
      return { ...prev, [source]: nextStatus };
    });
    if (
      prevVersion &&
      nextStatus.session_version &&
      prevVersion !== nextStatus.session_version
    ) {
      window.dispatchEvent(
        new CustomEvent('workbench:platform-session-changed', { detail: { source } }),
      );
    }
  }

  function recordError(source: string, err: unknown) {
    const msg = err instanceof Error ? err.message : '操作未完成，请稍候再试。';
    setErrors(prev => ({
      ...prev,
      [source]: msg,
    }));
  }

  useEffect(() => {
    window.dispatchEvent(new CustomEvent('workbench:platform-statuses', { detail: statuses }));
    try {
      if (typeof sessionStorage !== 'undefined' && Object.keys(statuses).length > 0) {
        sessionStorage.setItem('wb_platform_auth_cache_v1', JSON.stringify(statuses));
      }
    } catch {
      // ignore storage quota errors
    }
  }, [statuses]);

  const extractRequestedSource = (detail: unknown): string => {
    if (!detail) return '';
    if (typeof detail === 'string') {
      return detail === 'dengta' ? 'xiaoxiang' : detail;
    }
    if (typeof detail === 'object' && detail !== null) {
      const src = (detail as any).source || (detail as any).platform || (detail as any).id;
      if (typeof src === 'string') {
        return src === 'dengta' ? 'xiaoxiang' : src;
      }
    }
    return '';
  };

  useEffect(() => {
    const openHandler = (event: Event) => {
      const requestedSource = extractRequestedSource((event as CustomEvent).detail);
      setScopeFilter('all');
      setStateFilter('all');
      setSearchQuery('');
      if (requestedSource) {
        setFocusedPlatformKey(requestedSource);
      }
      onNavigateRef.current?.();
      if (
        requestedSource &&
        PLATFORM_AUTH_REGISTRY.some(item => item.key === requestedSource)
      ) {
        const current =
          statuses[requestedSource] ||
          (requestedSource === 'fengshen' ? fengshenStatus : undefined) ||
          {};
        if (current.state !== 'ready') {
          void handleStartLogin(requestedSource);
        }
      }
    };
    window.addEventListener('workbench:connections', openHandler);
    return () => window.removeEventListener('workbench:connections', openHandler);
  }, [statuses, fengshenStatus]);

  useEffect(() => {
    const preflightHandler = (event: any) => {
      const allItems = (event.detail || []).filter((item: any) => item && item.source);
      const unready = allItems.filter((item: any) => item.ready === false);
      const items = unready.length > 0 ? unready : allItems;
      setPreflightItems(items);
      setScopeFilter('all');
      setStateFilter('all');
      setSearchQuery('');
      if (items[0]?.source) {
        setFocusedPlatformKey(items[0].source);
      }
      onNavigateRef.current?.();
    };
    window.addEventListener(PREFLIGHT_EVENT, preflightHandler);
    return () => window.removeEventListener(PREFLIGHT_EVENT, preflightHandler);
  }, []);

  const isSourceReady = (source: string) => {
    const item = statuses[source] || (source === 'fengshen' && fengshenStatus) || {};
    return item.state === 'ready' && !item.offline;
  };

  useEffect(() => {
    if (preflightItems.length && !preflightItems.some(item => !isSourceReady(item.source))) {
      setPreflightItems([]);
      window.dispatchEvent(new Event(PREFLIGHT_RESOLVED_EVENT));
      onToastRef.current?.('所需平台认证已完成，正在自动继续任务', 'success');
    }
  }, [statuses, preflightItems, fengshenStatus]);

  function handleCancelPreflight() {
    if (preflightItems.length) {
      setPreflightItems([]);
      window.dispatchEvent(new Event(PREFLIGHT_CANCELLED_EVENT));
      onToastRef.current?.('已取消等待认证，本次任务未创建', 'info');
      onReturnPreviousRef.current?.();
    }
  }

  // 用户在等待认证期间主动点击左侧导航离开授权管理页时，自动取消等待并释放原提交状态
  const wasActiveRef = useRef(active);
  useEffect(() => {
    if (wasActiveRef.current && !active && preflightItems.length > 0) {
      setPreflightItems([]);
      window.dispatchEvent(new Event(PREFLIGHT_CANCELLED_EVENT));
      onToastRef.current?.('已取消等待认证，本次任务未创建', 'info');
    }
    wasActiveRef.current = active;
  }, [active, preflightItems.length]);

  useEffect(() => {
    if (!active) return;
    void fetchPlatformAuthJson(
      fetchRef.current,
      '/api/fengshen-downloads/platform-auth/warmup',
      {},
      6000,
    ).catch(() => {});
  }, [active]);

  useEffect(() => {
    let disposed = false;
    const controller = new AbortController();
    let summaryTimer: ReturnType<typeof setTimeout> | undefined;
    let activeTimer: ReturnType<typeof setTimeout> | undefined;
    const wrappedFetch = (url: string, init?: RequestInit) =>
      fetchRef.current(url, {
        ...init,
        signal: init?.signal ? AbortSignal.any([controller.signal, init.signal]) : controller.signal,
      });

    async function pollSummary() {
      if (document.visibilityState === 'visible') {
        try {
          const data = await fetchPlatformAuthJson(
            wrappedFetch,
            '/api/fengshen-downloads/platform-auth/summary',
            undefined,
            10000,
          );
          if (!disposed && data && typeof data.statuses === 'object' && data.statuses !== null) {
            if (
              typeof data.global_config_version === 'number' &&
              data.global_config_version !== globalConfigRef.current.version
            ) {
              void fetchGlobalWorkbenchConfig()
                .then(res => {
                  if (!disposed && res?.config) setGlobalWorkbenchConfig(res.config);
                })
                .catch(() => {});
            }
            for (const { key } of PLATFORM_AUTH_REGISTRY) {
              const item = data.statuses[key];
              if (item && typeof item === 'object') {
                updateStatus(key, { ...item, offline: false });
              }
            }
          }
        } catch {
          if (!disposed) {
            // Fallback to individual polling if summary fails
            await Promise.all(
              PLATFORM_AUTH_REGISTRY.map(async ({ key }) => {
                try {
                  const res = await fetchPlatformAuthJson(
                    wrappedFetch,
                    `/api/fengshen-downloads/platform-auth/${key}`,
                    undefined,
                    8000,
                  );
                  if (!disposed) updateStatus(key, { ...res, offline: false });
                } catch {
                  if (!disposed) {
                    setStatuses(prev => {
                      if (prev[key]?.offline === true) return prev;
                      return { ...prev, [key]: { ...prev[key], offline: true } };
                    });
                  }
                }
              }),
            );
          }
        }
      }
      if (!disposed) {
        const delay = active || activeSessionKey ? 3000 : 20000;
        summaryTimer = setTimeout(() => void pollSummary(), delay);
      }
    }

    async function pollActiveSource(source: string) {
      if (!source || disposed) return;
      if (document.visibilityState === 'visible') {
        try {
          const res = await fetchPlatformAuthJson(
            wrappedFetch,
            `/api/fengshen-downloads/platform-auth/${source}`,
            undefined,
            8000,
          );
          if (!disposed) updateStatus(source, { ...res, offline: false });
        } catch {
          // ignore transient poll error during active login
        }
      }
      if (!disposed && activeSessionKey === source) {
        activeTimer = setTimeout(() => void pollActiveSource(source), 450);
      }
    }

    void pollSummary();
    if (activeSessionKey) {
      void pollActiveSource(activeSessionKey);
    }
    return () => {
      disposed = true;
      controller.abort();
      clearTimeout(summaryTimer);
      clearTimeout(activeTimer);
    };
  }, [active, activeSessionKey]);

  useEffect(() => {
    if (!active && !statuses.baize?.session_version) return;
    let cancelled = false;
    void fetchPlatformAuthJson(
      apiFetch,
      '/api/fengshen-downloads/platform-auth/baize/accounts',
      undefined,
      15000,
    )
      .then(data => {
        if (!cancelled) setBaizeAccount(data);
      })
      .catch(() => {
        if (!cancelled) setBaizeAccount(null);
      });
    return () => {
      cancelled = true;
    };
  }, [active, statuses.baize?.session_version, apiFetch]);

  useEffect(() => {
    const timers: ReturnType<typeof setTimeout>[] = [];
    let staggerIdx = 0;
    for (const { key } of PLATFORM_AUTH_REGISTRY) {
      const st = statuses[key];
      const version = st?.session_version;
      if (
        version &&
        st.saved &&
        !st.busy &&
        !st.offline &&
        ['saved', 'partial'].includes(st.state || '') &&
        !locksRef.current.has(key) &&
        !checkedVersionsRef.current.has(key + version)
      ) {
        const delayMs = staggerIdx * 200;
        staggerIdx += 1;
        const launchTimer = setTimeout(() => {
          if (checkedVersionsRef.current.has(key + version) || !acquireLock(key, 'verify')) {
            return;
          }
          checkedVersionsRef.current.add(key + version);
          const controller = new AbortController();
          verifyControllersRef.current.set(key, controller);
          const timeoutId = setTimeout(
            () => controller.abort(),
            key === 'xiaoxiang' ? 45000 : 20000,
          );
          fetchRef
            .current(`/api/fengshen-downloads/platform-auth/${key}/check${key === 'xiaoxiang' ? '?deep=true' : ''}`, {
              method: 'POST',
              credentials: 'same-origin',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({}),
              signal: controller.signal,
            })
            .then(async response => {
              const payload = await response.json().catch(() => null);
              if (!response.ok || !payload || typeof payload !== 'object') {
                const detail =
                payload && typeof payload.detail === 'string' ? payload.detail : '';
              const err = new Error(detail || '操作未完成，请稍候再试。') as Error & {
                status?: number;
              };
              err.status = response.status;
              throw err;
            }
            return payload;
          })
          .then(res =>
            setStatuses(prev =>
              prev[key]?.session_version === version ? { ...prev, [key]: res } : prev,
            ),
          )
          .catch(err => {
            const isAbort = err instanceof Error && err.name === 'AbortError';
            const status = (err as { status?: number } | null)?.status;
            const msg = err instanceof Error ? err.message : '';
            if (isAbort || status === 409 || msg.includes('正在检测或切换')) {
              return;
            }
            recordError(key, err);
          })
          .finally(() => {
            clearTimeout(timeoutId);
            if (verifyControllersRef.current.get(key) === controller) {
              verifyControllersRef.current.delete(key);
            }
            releaseLock(key, 'verify');
          });
        }, delayMs);
        timers.push(launchTimer);
      }
    }
    return () => {
      timers.forEach(clearTimeout);
    };
  }, [statuses]);

  useEffect(() => {
    if (
      activeSessionKey &&
      statuses[activeSessionKey]?.state === 'ready' &&
      !statuses[activeSessionKey]?.busy &&
      !statuses[activeSessionKey]?.credential_prompt
    ) {
      setActiveSessionKey('');
    }
  }, [statuses, activeSessionKey]);

  async function handleStartLogin(source: string, forceRelogin = false, startQr = false) {
    if (!acquireLock(source, 'login')) return;
    setFocusedPlatformKey(source);
    try {
      const cached = statuses[source] || {};
      if (isPlatformShared(source as PlatformChannelKey, globalConfigRef.current) && cached.can_manage === false) {
        recordError(
          source,
          new Error('该平台为全局共享连接，请联系系统管理员或授权维护人操作'),
        );
        return;
      }
      if (source === 'fengshen') {
        if (!forceRelogin && cached.state === 'ready') {
          onToastRef.current?.('当前账户已处于连接就绪状态', 'info');
          return;
        }
        onOpenFengshen();
        return;
      }
      if (!forceRelogin && cached.state === 'ready') {
        onToastRef.current?.('当前账户已处于连接就绪状态', 'info');
        return;
      }
      // 立即弹出统一认证窗并展示加载反馈，避免点击后先等待状态预检造成卡顿感
      setActiveSessionKey(source);
      // 新蓝橙默认使用账号密码直连登录，不主动拉起钉钉扫码浏览器；仅在用户主动切换扫码时启动
      if (source === 'lanorange_mdr' && !startQr) {
        return;
      }
      if (
        !cached.cancelling &&
        (['starting', 'waiting_login', 'refreshing'].includes(cached.state || '') || cached.busy)
      ) {
        return;
      }
      setStatuses(prev => ({
        ...prev,
        [source]: {
          ...prev[source],
          state: 'starting',
          busy: true,
          message:
            source === 'lanorange' || source === 'lanorange_mdr'
              ? '正在准备钉钉扫码环境…'
              : '正在连接官方认证入口…',
        },
      }));
      const started = await fetchPlatformAuthJson(
        apiFetch,
        `/api/fengshen-downloads/source-auth/${source}/start`,
        {},
      );
      updateStatus(source, started);
    } catch (err) {
      recordError(source, err);
    } finally {
      releaseLock(source, 'login');
    }
  }

  async function handlePasswordLogin(
    source: string,
    payload: { username: string; password: string; save: boolean; useSaved: boolean },
  ) {
    if (!acquireLock(source, 'login')) return;
    try {
      const result = await fetchPlatformAuthJson(
        apiFetch,
        `/api/fengshen-downloads/source-auth/${source}/password-login`,
        {
          username: payload.username,
          password: payload.password,
          save: payload.save,
          use_saved: payload.useSaved,
        },
        25000,
      );
      updateStatus(source, result);
      const refreshed = await fetchPlatformAuthJson(
        apiFetch,
        `/api/fengshen-downloads/platform-auth/${source}`,
        undefined,
        15000,
      ).catch(() => null);
      if (refreshed) updateStatus(source, refreshed);
      onToastRef.current?.('蓝橙账号密码登录成功', 'success');
      setActiveSessionKey(null);
      onRefreshAll();
    } finally {
      releaseLock(source, 'login');
    }
  }

  async function handleCheckAccountSlot(
    source: ConnectionChipKey,
    slot: PlatformAccountSlotViewModel,
  ) {
    if (!acquireLock(source, 'verify')) return;
    try {
      const next = await fetchPlatformAuthJson(
        apiFetch,
        `/api/fengshen-downloads/platform-auth/${source}/accounts/${encodeURIComponent(slot.slotId)}/check`,
        {},
        20000,
      );
      updateStatus(source, next);
      onToastRef.current?.(`已完成账户「${slot.displayTitle}」状态检测`, 'success');
    } catch (err) {
      recordError(source, err);
    } finally {
      releaseLock(source, 'verify');
    }
  }

  async function handleAddNewAccount(card: PlatformAuthCardViewModel) {
    const source = card.entry.key;
    if (!acquireLock(source, 'add-account')) return;
    setFocusedPlatformKey(source);
    try {
      const prepared = await fetchPlatformAuthJson(
        apiFetch,
        `/api/fengshen-downloads/platform-auth/${source}/accounts/prepare-add`,
        {},
        15000,
      );
      updateStatus(source, prepared);
      if (source === 'fengshen') {
        onOpenFengshen();
        onToastRef.current?.('已保留现有风神账户，请在登录窗口中登录新账户', 'info');
        return;
      }
      setActiveSessionKey(source);
      const started = await fetchPlatformAuthJson(
        apiFetch,
        `/api/fengshen-downloads/source-auth/${source}/start`,
        {},
      );
      updateStatus(source, started);
      onToastRef.current?.(`已保留原${card.entry.shortName}账户至账户列表，请继续登录新账户`, 'info');
    } catch (err) {
      recordError(source, err);
    } finally {
      releaseLock(source, 'add-account');
    }
  }

  async function handleActivateAccountSlot(
    source: ConnectionChipKey,
    slot: PlatformAccountSlotViewModel,
  ) {
    if (slot.isActive) return;
    if (!acquireLock(source, 'switch-account')) return;
    setFocusedPlatformKey(source);
    if (activeSessionKey === source) {
      setActiveSessionKey('');
    }
    if (source === 'fengshen') {
      window.dispatchEvent(new CustomEvent('workbench:fengshen-cancel-login'));
    }
    setErrors(prev => {
      if (!prev[source]) return prev;
      const next = { ...prev };
      delete next[source];
      return next;
    });
    try {
      const res = await fetchPlatformAuthJson(
        apiFetch,
        `/api/fengshen-downloads/platform-auth/${source}/accounts/${encodeURIComponent(slot.slotId)}/activate`,
        {},
        20000,
      );
      if (res?.session_version) {
        checkedVersionsRef.current.add(source + res.session_version);
      }
      updateStatus(source, { ...res, offline: false });
      window.dispatchEvent(
        new CustomEvent('workbench:platform-session-changed', { detail: { source } }),
      );
      onToastRef.current?.(`已切换至「${slot.displayTitle}」作为当前生效账户`, 'success');
    } catch (err) {
      recordError(source, err);
    } finally {
      releaseLock(source, 'switch-account');
    }
  }

  async function handleReloginAccountSlot(
    source: ConnectionChipKey,
    slot: PlatformAccountSlotViewModel,
  ) {
    if (
      supportsMultiAccount(source) &&
      !slot.isActive &&
      slot.slotId !== 'active_default'
    ) {
      await handleActivateAccountSlot(source, slot);
    }
    await handleStartLogin(source, true);
  }

  async function handleSaveAccountAlias(source: ConnectionChipKey, slotId: string) {
    if (!acquireLock(source, 'alias')) return;
    try {
      const res = await fetchPlatformAuthJson(
        apiFetch,
        `/api/fengshen-downloads/platform-auth/${source}/accounts/${encodeURIComponent(slotId)}/alias`,
        { alias: editingAliasValue.trim() },
        10000,
      );
      updateStatus(source, { ...res, offline: false });
      setEditingSlotKey('');
      setEditingAliasValue('');
      onToastRef.current?.('已更新账户备注名称', 'success');
    } catch (err) {
      recordError(source, err);
    } finally {
      releaseLock(source, 'alias');
    }
  }

  async function handleRemoveAccountSlot(
    source: ConnectionChipKey,
    slot: PlatformAccountSlotViewModel,
  ) {
    if (slot.slotId === 'active_default') {
      await handleLogout(source);
      return;
    }
    if (!acquireLock(source, 'remove-account')) return;
    setFocusedPlatformKey(source);
    try {
      const res = await fetchPlatformAuthJson(
        apiFetch,
        `/api/fengshen-downloads/platform-auth/${source}/accounts/${encodeURIComponent(slot.slotId)}/remove`,
        {},
        20000,
      );
      updateStatus(source, { ...res, offline: false });
      if (activeSessionKey === source && !res.saved) {
        setActiveSessionKey('');
      }
      onToastRef.current?.(
        res.active_account_id
          ? `已移除「${slot.displayTitle}」，并自动切换至其余在线账户`
          : `已退出并移除账户「${slot.displayTitle}」`,
        'info',
      );
    } catch (err) {
      recordError(source, err);
    } finally {
      releaseLock(source, 'remove-account');
    }
  }

  async function handleLogout(source: string, silentForSwitch = false): Promise<boolean> {
    if (!acquireLock(source, 'logout')) return false;
    setFocusedPlatformKey(source);
    try {
      const current = await fetchPlatformAuthJson(
        apiFetch,
        `/api/fengshen-downloads/platform-auth/${source}`,
        undefined,
        10000,
      );
      if (!current.session_version) {
        if (silentForSwitch) return true;
        throw new Error('登录状态暂未读到，请稍候再点退出。');
      }
      const loggedOut = await fetchPlatformAuthJson(
        apiFetch,
        `/api/fengshen-downloads/platform-auth/${source}/logout`,
        { confirm: true, session_version: current.session_version },
        30000,
      );
      updateStatus(source, loggedOut);
      if (activeSessionKey === source) setActiveSessionKey('');
      if (!silentForSwitch) {
        onToastRef.current?.('已安全退出并清除当前平台账户会话', 'info');
      }
      return true;
    } catch (err) {
      recordError(source, err);
      return false;
    } finally {
      releaseLock(source, 'logout');
    }
  }

  async function handleCheckPlatform(source: ConnectionChipKey) {
    setFocusedPlatformKey(source);
    const st = statuses[source] || (source === 'fengshen' ? fengshenStatus : undefined) || {};
    const version = st?.session_version;
    if (!acquireLock(source, 'verify')) return;
    const controller = new AbortController();
    verifyControllersRef.current.set(source, controller);
    const timeoutId = setTimeout(
      () => controller.abort(),
      source === 'xiaoxiang' ? 45000 : 20000,
    );
    try {
      const wrappedFetch: typeof apiFetch = (url, init) =>
        fetchRef.current(url, {
          ...init,
          signal: init?.signal ? AbortSignal.any([controller.signal, init.signal]) : controller.signal,
        });
      if (st?.saved && !st?.busy && !st?.offline && version) {
        const res = await fetchPlatformAuthJson(
          wrappedFetch,
          `/api/fengshen-downloads/platform-auth/${source}/check${source === 'xiaoxiang' ? '?deep=true' : ''}`,
          {},
          source === 'xiaoxiang' ? 45000 : 20000,
        );
        updateStatus(source, { ...res, offline: false });
      } else {
        const res = await fetchPlatformAuthJson(
          wrappedFetch,
          `/api/fengshen-downloads/platform-auth/${source}`,
          undefined,
          10000,
        );
        updateStatus(source, { ...res, offline: false });
      }
      const now = new Date();
      setLastInspectedAt(
        `${String(now.getHours()).padStart(2, '0')}:${String(now.getMinutes()).padStart(2, '0')}:${String(now.getSeconds()).padStart(2, '0')}`,
      );
    } catch (err) {
      const isAbort = err instanceof Error && err.name === 'AbortError';
      const status = (err as { status?: number } | null)?.status;
      const msg = err instanceof Error ? err.message : '';
      if (!isAbort && status !== 409 && !msg.includes('正在检测或切换')) {
        recordError(source, err);
      }
    } finally {
      clearTimeout(timeoutId);
      if (verifyControllersRef.current.get(source) === controller) {
        verifyControllersRef.current.delete(source);
      }
      releaseLock(source, 'verify');
    }
  }

  async function handleCheckAllPlatforms() {
    const promises = PLATFORM_AUTH_REGISTRY.map(item => handleCheckPlatform(item.key));
    await Promise.allSettled(promises);
    onToastRef.current?.('已完成全部平台账户连通性巡检', 'info');
  }

  const activeSessionRef = useRef<string>('');
  activeSessionRef.current = activeSessionKey;
  const statusesRef = useRef<Record<string, PlatformRawAuthStatus>>(statuses);
  statusesRef.current = statuses;

  function cancelActiveAuthSession(source: string, keepalive = false) {
    const current = statusesRef.current[source];
    if (!shouldCancelAuthOnModalClose(source, current)) {
      return;
    }
    if (!keepalive) {
      setStatuses(prev => {
        const existing = prev[source];
        if (!existing) return prev;
        return {
          ...prev,
          [source]: {
            ...existing,
            cancelling: true,
            message: '正在收起认证窗口并保留原有会话…',
          },
        };
      });
    }
    void fetchRef.current(`/api/fengshen-downloads/platform-auth/${source}/cancel`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: '{}',
      keepalive,
    })
      .then(async res => {
        if (keepalive || !res.ok) return;
        const data = await res.json().catch(() => null);
        if (data && typeof data === 'object') {
          updateStatus(source, { ...data, offline: false });
        }
      })
      .catch(() => {
        // 静默兜底：后台空闲超时也会自动回收无头浏览器
      });
  }

  function handleCloseAuthModal(source: string) {
    setActiveSessionKey('');
    cancelActiveAuthSession(source, false);
  }

  useEffect(() => {
    const onPageHide = () => {
      const openSource = activeSessionRef.current;
      if (openSource) {
        cancelActiveAuthSession(openSource, true);
      }
    };
    window.addEventListener('pagehide', onPageHide);
    return () => {
      window.removeEventListener('pagehide', onPageHide);
      const openSource = activeSessionRef.current;
      if (openSource) {
        cancelActiveAuthSession(openSource, true);
      }
    };
  }, []);

  async function handleCredential(action: 'save' | 'skip') {
    const source = activeSessionKey;
    if (!source || !acquireLock(source, 'credential')) return;
    try {
      const next = await fetchPlatformAuthJson(
        apiFetch,
        `/api/fengshen-downloads/source-auth/${source}/credentials`,
        { action },
        30000,
      );
      updateStatus(source, next);
      onToastRef.current?.(
        action === 'save' ? '已保存本机加密登录凭据' : '已设为仅当前会话有效',
        'info',
      );
    } catch (err) {
      recordError(source, err);
    } finally {
      releaseLock(source, 'credential');
    }
  }

  const allCards = useMemo(
    () =>
      buildPlatformAuthCardViewModels({
        statuses,
        fengshenFallback: fengshenStatus,
        baizeAccount,
        pendingActions,
        errors,
        isAdmin,
        canManageSharedAuth,
        globalConfig,
      }),
    [statuses, fengshenStatus, baizeAccount, pendingActions, errors, isAdmin, canManageSharedAuth, globalConfig],
  );

  const overview = useMemo(() => summarizePlatformAuthOverview(allCards), [allCards]);

  const filteredCards = useMemo(
    () =>
      filterPlatformAuthCards(allCards, {
        query: searchQuery,
        scope: scopeFilter,
        state: stateFilter,
      }),
    [allCards, searchQuery, scopeFilter, stateFilter],
  );

  const anyVerifying = Object.keys(pendingActions).length > 0;
  const activeDef = PLATFORM_AUTH_REGISTRY.find(item => item.key === activeSessionKey);
  const activeStatus = statuses[activeSessionKey] || {};

  const groupedSections = useMemo(() => {
    if (scopeFilter !== 'all') {
      return [
        {
          id: scopeFilter,
          title: scopeFilter === 'personal' ? '个人独立通道' : '全局共享通道',
          caption:
            scopeFilter === 'personal'
              ? '仅当前工作空间独享会话，支持多账户驻留秒切'
              : '全员复用主机统一连接，由管理员或维护人统一授权',
          items: filteredCards,
        },
      ];
    }
    const personal = filteredCards.filter(c => c.entry.scope === 'personal');
    const shared = filteredCards.filter(c => c.entry.scope === 'shared');
    const sections: { id: string; title: string; caption: string; items: PlatformAuthCardViewModel[] }[] = [];
    if (personal.length > 0) {
      sections.push({
        id: 'personal',
        title: '个人独立通道',
        caption: '当前工作空间独享会话 · 支持多账户驻留切换',
        items: personal,
      });
    }
    if (shared.length > 0) {
      sections.push({
        id: 'shared',
        title: '全局共享通道',
        caption: '全员复用主机统一连接 · 统一维护授权',
        items: shared,
      });
    }
    return sections;
  }, [filteredCards, scopeFilter]);

  return (
    <>
      {active && (
        <div className="w-full space-y-3.5 pb-6" data-testid="platform-auth-center-page">
          {/* 预检拦截引导横幅（仅在任务被授权阻塞时显示） */}
          {preflightItems.length > 0 && (
            <div
              role="status"
              className="rounded-xl border border-[var(--wbx-warn-border)] bg-[var(--wbx-warn-soft)] px-4 py-2.5 flex flex-wrap items-center justify-between gap-3"
            >
              <div className="flex items-center gap-2.5 min-w-0">
                <AlertTriangle className="w-4 h-4 text-[var(--wbx-warn)] shrink-0" />
                <div className="min-w-0 text-[12.5px] text-[var(--wbx-warn)]">
                  <span className="font-semibold">
                    当前任务需先完成授权：{preflightItems.map(item => item.label).join('、')}
                  </span>
                  <span className="text-[var(--wbx-warn)] ml-2">完成后将自动继续执行</span>
                </div>
              </div>
              <div className="flex items-center gap-2 shrink-0">
                {preflightItems[0]?.source && (
                  <button
                    type="button"
                    onClick={() => void handleStartLogin(preflightItems[0].source)}
                    className="h-7.5 px-3 rounded-lg bg-amber-600 hover:bg-amber-700 text-white text-[12px] font-semibold transition cursor-pointer"
                  >
                    立即验证
                  </button>
                )}
                <button
                  type="button"
                  onClick={handleCancelPreflight}
                  className="h-7.5 px-2.5 rounded-lg border border-[var(--wbx-warn-border)] bg-[var(--wbx-surface)] hover:bg-[var(--wbx-surface-hover)] text-[var(--wbx-warn)] text-[12px] font-medium transition cursor-pointer"
                >
                  取消等待
                </button>
              </div>
            </div>
          )}

          {/* 一体化授权管理工作台容器：整合顶栏概览 + 筛选检索 + 统一双列宽卡片 */}
          <div className="rounded-2xl bg-[var(--wbx-surface)] border border-[var(--wbx-border)] shadow-[0_1px_4px_rgba(15,23,42,0.035)] overflow-hidden">
            {/* 1. 顶栏标题与全局概览区 */}
            <div className="px-5 sm:px-6 py-4 border-b border-[var(--wbx-border)] flex flex-wrap items-center justify-between gap-3">
              <div className="flex flex-wrap items-center gap-x-3.5 gap-y-1.5 min-w-0">
                <h1 className="text-[16px] font-bold text-[var(--wbx-text)] tracking-tight leading-none">
                  授权管理
                </h1>
                <span className="hidden sm:inline-block h-3.5 w-px bg-[var(--wbx-border-strong)]" aria-hidden="true" />
                <div className="text-[12px] text-[var(--wbx-text-secondary)] tabular-nums flex flex-wrap items-center gap-x-3 gap-y-1">
                  <span className="inline-flex items-center gap-1.5">
                    <span
                      className={`w-1.5 h-1.5 rounded-full ${
                        overview.readyCount > 0 ? 'bg-emerald-500' : 'bg-[var(--wbx-border-strong)]'
                      }`}
                      aria-hidden="true"
                    />
                    <span>
                      已就绪{' '}
                      <strong className="font-semibold text-[var(--wbx-text)]">
                        {overview.readyCount}/{overview.totalCount}
                      </strong>
                    </span>
                  </span>
                  <span className="text-[var(--wbx-border-strong)]" aria-hidden="true">·</span>
                  <span>
                    已驻留{' '}
                    <strong className="font-semibold text-[var(--wbx-text)]">
                      {overview.totalLoggedAccountsCount}
                    </strong>{' '}
                    个账户
                  </span>
                  {overview.attentionCount > 0 && (
                    <>
                      <span className="text-[var(--wbx-border-strong)]" aria-hidden="true">·</span>
                      <button
                        type="button"
                        onClick={() => setStateFilter('attention')}
                        className="text-[var(--wbx-warn)] hover:underline font-medium cursor-pointer"
                      >
                        待验证 <strong className="font-semibold">{overview.attentionCount}</strong>
                      </button>
                    </>
                  )}
                  {lastInspectedAt && (
                    <>
                      <span className="text-[var(--wbx-border-strong)]" aria-hidden="true">·</span>
                      <span className="text-[var(--wbx-text-subtle)]">上次巡检 {lastInspectedAt}</span>
                    </>
                  )}
                </div>
              </div>

              <button
                type="button"
                disabled={anyVerifying}
                onClick={() => void handleCheckAllPlatforms()}
                className="h-8.5 inline-flex items-center gap-1.5 rounded-lg bg-[var(--wbx-primary-solid)] hover:bg-[var(--wbx-primary-solid-hover)] text-white px-3.5 text-[12px] font-semibold shadow-xs transition cursor-pointer whitespace-nowrap disabled:opacity-60"
              >
                <RefreshCw className={`w-3.5 h-3.5 ${anyVerifying ? 'animate-spin' : ''}`} />
                <span>一键巡检全部</span>
              </button>
            </div>

            {/* 2. 融合式筛选与检索工具条 */}
            <div className="px-5 sm:px-6 py-2.5 border-b border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)] flex flex-wrap items-center justify-between gap-2.5">
              <div className="flex flex-wrap items-center gap-2.5">
                <div
                  className="inline-flex items-center gap-0.5 p-0.5 rounded-lg bg-[var(--wbx-surface-muted)]"
                  role="group"
                  aria-label="按通道归属筛选"
                >
                  {(
                    [
                      ['all', `全部 ${overview.totalCount}`],
                      ['personal', `个人 ${overview.personalCount}`],
                      ['shared', `共享 ${overview.sharedCount}`],
                    ] as [PlatformScopeFilter, string][]
                  ).map(([key, label]) => (
                    <button
                      key={key}
                      type="button"
                      onClick={() => setScopeFilter(key)}
                      className={`h-7 px-2.5 rounded-md text-[12px] transition whitespace-nowrap cursor-pointer tabular-nums ${
                        scopeFilter === key
                          ? 'bg-[var(--wbx-surface)] text-[var(--wbx-text)] shadow-xs font-semibold'
                          : 'text-[var(--wbx-text-secondary)] hover:text-[var(--wbx-text)]'
                      }`}
                    >
                      {label}
                    </button>
                  ))}
                </div>

                <span className="hidden sm:inline-block w-px h-4 bg-[var(--wbx-border-strong)]" aria-hidden="true" />

                <div
                  className="inline-flex items-center gap-1"
                  role="group"
                  aria-label="按连接状态筛选"
                >
                  {(
                    [
                      ['all', '全部状态'],
                      ['ready', '已就绪'],
                      ['attention', '待验证'],
                      ['idle', '未登录'],
                    ] as [PlatformStateFilter, string][]
                  ).map(([key, label]) => (
                    <button
                      key={key}
                      type="button"
                      onClick={() => setStateFilter(key)}
                      className={`h-7 px-2.5 rounded-md text-[12px] transition whitespace-nowrap cursor-pointer ${
                        stateFilter === key
                          ? 'bg-[var(--wbx-primary-soft)] text-[var(--wbx-primary)] font-semibold ring-1 ring-inset ring-[var(--wbx-primary-border)]'
                          : 'text-[var(--wbx-text-secondary)] hover:bg-[var(--wbx-surface-hover)] hover:text-[var(--wbx-text)]'
                      }`}
                    >
                      {label}
                    </button>
                  ))}
                </div>
              </div>

              <div className="relative w-full sm:w-[248px]">
                <Search className="w-3.5 h-3.5 text-[var(--wbx-text-subtle)] absolute left-2.5 top-1/2 -translate-y-1/2 pointer-events-none" />
                <input
                  type="text"
                  value={searchQuery}
                  onChange={e => setSearchQuery(e.target.value)}
                  placeholder="搜索平台、业务或账号..."
                  aria-label="搜索平台或绑定账号"
                  className="w-full h-8 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface)] pl-8 pr-7 text-[12px] text-[var(--wbx-text)] placeholder:text-[var(--wbx-text-subtle)] transition focus:outline-none focus:border-[var(--wbx-primary)] focus:ring-2 focus:ring-[var(--wbx-primary-soft)]"
                />
                {searchQuery && (
                  <button
                    type="button"
                    aria-label="清空搜索"
                    onClick={() => setSearchQuery('')}
                    className="absolute right-2 top-1/2 -translate-y-1/2 text-[var(--wbx-text-subtle)] hover:text-[var(--wbx-text)] cursor-pointer"
                  >
                    <X className="w-3.5 h-3.5" />
                  </button>
                )}
              </div>
            </div>

            {/* 3. 分组统一双列宽卡片矩阵（顶部对齐 items-start，避免多账户时同行卡片拉伸变形） */}
            {filteredCards.length === 0 ? (
              <div className="py-14 px-6 text-center space-y-2.5">
                <div className="w-9 h-9 rounded-lg bg-[var(--wbx-surface-muted)] text-[var(--wbx-text-secondary)] flex items-center justify-center mx-auto">
                  <KeyRound className="w-4 h-4" />
                </div>
                <div className="text-[13px] font-semibold text-[var(--wbx-text)]">
                  未找到匹配的业务平台或账户
                </div>
                <button
                  type="button"
                  onClick={() => {
                    setSearchQuery('');
                    setScopeFilter('all');
                    setStateFilter('all');
                  }}
                  className="h-7.5 px-3 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface)] hover:bg-[var(--wbx-surface-hover)] text-[12px] font-medium text-[var(--wbx-text)] transition cursor-pointer"
                >
                  重置筛选
                </button>
              </div>
            ) : (
              <div
                className="p-5 sm:p-6 space-y-6 bg-[var(--wbx-surface-subtle)]"
                role="list"
                aria-label="业务系统平台账户列表"
              >
                {groupedSections.map(section => (
                  <section key={section.id} className="space-y-3">
                    {/* 分组标题条 */}
                    <div className="flex items-center justify-between gap-3 px-0.5">
                      <div className="flex items-center gap-2">
                        <span
                          className={`w-1 h-3.5 rounded-full ${
                            section.id === 'personal' ? 'bg-[var(--wbx-primary-solid)]' : 'bg-indigo-500'
                          }`}
                          aria-hidden="true"
                        />
                        <h2 className="text-[13px] font-bold text-[var(--wbx-text)] tracking-tight">
                          {section.title}
                        </h2>
                        <span className="inline-flex items-center justify-center min-w-[20px] h-4.5 px-1.5 rounded-full bg-[var(--wbx-surface-muted)] text-[11px] font-medium text-[var(--wbx-text-secondary)] tabular-nums">
                          {section.items.length}
                        </span>
                      </div>
                      <span className="hidden sm:inline text-[11.5px] text-[var(--wbx-text-muted)]">
                        {section.caption}
                      </span>
                    </div>

                    {/* 统一 2 列对称宽卡片 + items-start 顶部对齐：个人与共享通道列宽一致，单卡多账户增高绝不拉伸同行卡片 */}
                    <div className="grid grid-cols-1 lg:grid-cols-2 items-start gap-4">
                      {section.items.map(card => {
                        const { entry, badge, accounts } = card;
                        const Icon = PLATFORM_ICONS[entry.key] || Compass;
                        const isFocused = focusedPlatformKey === entry.key;
                        const pendingAction = pendingActions[entry.key];
                        const warnProbes = card.probes.filter(p => p.tone === 'warn');
                        const topStripeClass =
                          badge.tone === 'ready'
                            ? 'bg-emerald-500/70'
                            : badge.tone === 'warn'
                              ? 'bg-amber-400/80'
                              : badge.tone === 'busy'
                                ? 'bg-[var(--wbx-primary-solid)]/75'
                                : 'bg-transparent';

                        return (
                          <article
                            key={entry.key}
                            role="listitem"
                            data-platform-card={entry.key}
                            className={`relative rounded-xl bg-[var(--wbx-surface)] border overflow-hidden flex flex-col transition-all duration-150 ${
                              isFocused
                                ? 'border-[var(--wbx-primary)] ring-2 ring-[var(--wbx-primary-soft)] shadow-sm'
                                : 'border-[var(--wbx-border)] hover:border-[var(--wbx-border-strong)] shadow-[0_1px_2px_rgba(15,23,42,0.03)] hover:shadow-[0_6px_16px_rgba(15,23,42,0.05)]'
                            }`}
                          >
                            {/* 顶部状态微感色条 */}
                            <div className={`h-[2px] w-full ${topStripeClass}`} aria-hidden="true" />

                            <div className="p-4 sm:px-5 sm:py-4 flex flex-col">
                              {/* 卡片头栏：左侧平台标识 + 右侧紧凑状态与操作区 */}
                              <div className="flex items-start justify-between gap-3">
                                <div className="flex items-start gap-3 min-w-0 flex-1">
                                  <span
                                    className={`w-10 h-10 rounded-xl flex items-center justify-center shrink-0 ${
                                      ACCENT_ICON_STYLES[entry.accent] || ACCENT_ICON_STYLES.sky
                                    }`}
                                    aria-hidden="true"
                                  >
                                    <Icon size={18} />
                                  </span>

                                  <div className="min-w-0 flex-1 pt-0.5">
                                    <div className="flex items-center gap-2 min-w-0">
                                      <h3 className="text-[15px] font-bold text-[var(--wbx-text)] tracking-tight leading-snug truncate">
                                        {entry.displayName}
                                      </h3>
                                      {accounts.length > 1 && (
                                        <span className="text-[11px] font-semibold text-[var(--wbx-primary)] bg-[var(--wbx-primary-soft)] px-1.5 py-0.5 rounded-md tabular-nums shrink-0">
                                          {accounts.length} 账户
                                        </span>
                                      )}
                                    </div>
                                    <p
                                      className="text-[12px] text-[var(--wbx-text-secondary)] mt-0.5 truncate"
                                      title={`${entry.authMethodLabel} · ${entry.businessLine}`}
                                    >
                                      <span>{entry.authMethodLabel}</span>
                                      <span className="mx-1.5 text-[var(--wbx-text-subtle)]" aria-hidden="true">
                                        ·
                                      </span>
                                      <span className="text-[var(--wbx-text-muted)]">{entry.businessLine}</span>
                                    </p>
                                  </div>
                                </div>

                                {/* 右侧：状态徽章 + 连通性刷新 + 精简主操作按钮（永不折行挤压） */}
                                <div className="flex items-center gap-1.5 shrink-0">
                                  <span
                                    className={`inline-flex items-center gap-1.5 h-7.5 px-2.5 rounded-lg text-[11.5px] font-medium tabular-nums whitespace-nowrap ${
                                      badge.tone === 'ready'
                                        ? 'bg-[var(--wbx-success-soft)] text-[var(--wbx-success)]'
                                        : badge.tone === 'warn'
                                          ? 'bg-[var(--wbx-warn-soft)] text-[var(--wbx-warn)]'
                                          : badge.tone === 'busy'
                                            ? 'bg-[var(--wbx-primary-soft)] text-[var(--wbx-primary)]'
                                            : 'bg-[var(--wbx-surface-muted)] text-[var(--wbx-text-secondary)]'
                                    }`}
                                  >
                                    <span
                                      className={`w-1.5 h-1.5 rounded-full shrink-0 ${
                                        badge.tone === 'ready'
                                          ? 'bg-emerald-500'
                                          : badge.tone === 'warn'
                                            ? 'bg-amber-500'
                                            : badge.tone === 'busy'
                                              ? 'bg-[var(--wbx-primary-solid)]'
                                              : 'bg-slate-400'
                                      }`}
                                      aria-hidden="true"
                                    />
                                    <span>{badge.label}</span>
                                  </span>

                                  <button
                                    type="button"
                                    disabled={Boolean(pendingAction)}
                                    onClick={() => void handleCheckPlatform(entry.key)}
                                    title="检测该平台连通性"
                                    aria-label={`检测${entry.displayName}连接`}
                                    className="w-7.5 h-7.5 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface)] text-[var(--wbx-text-muted)] hover:text-[var(--wbx-text)] hover:border-[var(--wbx-border-strong)] hover:bg-[var(--wbx-surface-hover)] inline-flex items-center justify-center transition cursor-pointer disabled:opacity-45"
                                  >
                                    <RefreshCw
                                      className={`w-3.5 h-3.5 ${pendingAction === 'verify' ? 'animate-spin' : ''}`}
                                    />
                                  </button>

                                  {accounts.length === 0 ? (
                                    card.canManage ? (
                                      <button
                                        type="button"
                                        disabled={Boolean(pendingAction && pendingAction !== 'verify')}
                                        onClick={() => void handleStartLogin(entry.key, true)}
                                        className={`h-7.5 px-3 rounded-lg text-[12px] font-semibold inline-flex items-center justify-center gap-1.5 transition duration-150 cursor-pointer disabled:opacity-55 whitespace-nowrap ${
                                          badge.tone === 'warn'
                                            ? 'bg-amber-500 hover:bg-amber-600 text-white shadow-xs'
                                            : 'border border-[var(--wbx-primary-border)] bg-[var(--wbx-primary-soft)] text-[var(--wbx-primary)] hover:bg-[var(--wbx-primary-solid-hover)] hover:text-white hover:border-[var(--wbx-primary)]'
                                        }`}
                                      >
                                        <LogIn className="w-3.5 h-3.5" />
                                        <span>{badge.tone === 'warn' ? '重新验证' : '登录授权'}</span>
                                      </button>
                                    ) : (
                                      <span className="px-2 text-[11.5px] text-[var(--wbx-text-subtle)] whitespace-nowrap">
                                        管理员维护
                                      </span>
                                    )
                                  ) : (
                                    card.canManage && supportsMultiAccount(entry.key) && (
                                      <button
                                        type="button"
                                        disabled={Boolean(pendingAction && pendingAction !== 'verify')}
                                        onClick={() => void handleAddNewAccount(card)}
                                        title="保持现有账户在线，再同时登录另一个账户"
                                        className="h-7.5 px-2.5 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface)] hover:border-[var(--wbx-primary)] hover:text-[var(--wbx-primary)] hover:bg-[var(--wbx-primary-soft)] text-[var(--wbx-text-secondary)] text-[12px] font-medium inline-flex items-center justify-center gap-1 transition cursor-pointer disabled:opacity-50 whitespace-nowrap"
                                      >
                                        <Plus className="w-3.5 h-3.5" />
                                        <span>添加账户</span>
                                      </button>
                                    )
                                  )}
                                </div>
                              </div>

                              {/* 中部主体区：结构化双行多账户列表 或 紧凑未登录引导态 */}
                              {accounts.length > 0 ? (
                                <div
                                  className="mt-3.5 rounded-xl bg-[var(--wbx-surface-subtle)] border border-[var(--wbx-border)] divide-y divide-[var(--wbx-border)] overflow-hidden"
                                  role="list"
                                  aria-label={`${entry.displayName}已登录账户列表`}
                                >
                                  {accounts.map(slot => {
                                    const compositeKey = `${entry.key}:${slot.slotId}`;
                                    const isEditingAlias = editingSlotKey === compositeKey;

                                    return (
                                      <div
                                        key={slot.slotId}
                                        role="listitem"
                                        className={`px-3.5 py-2.5 transition-colors ${
                                          slot.isActive
                                            ? 'bg-[var(--wbx-primary-soft)]/75'
                                            : 'bg-transparent hover:bg-[var(--wbx-surface-hover)]'
                                        }`}
                                      >
                                        {isEditingAlias ? (
                                          <div className="flex items-center gap-2">
                                            <input
                                              type="text"
                                              value={editingAliasValue}
                                              onChange={e => setEditingAliasValue(e.target.value)}
                                              placeholder="输入账户备注名（如：闪购主号）"
                                              aria-label="账户备注名称"
                                              autoFocus
                                              onKeyDown={e => {
                                                if (e.key === 'Enter') {
                                                  void handleSaveAccountAlias(entry.key, slot.slotId);
                                                } else if (e.key === 'Escape') {
                                                  setEditingSlotKey('');
                                                }
                                              }}
                                              className="flex-1 h-7 rounded-md border border-[var(--wbx-primary)] bg-[var(--wbx-surface)] px-2.5 text-[12px] text-[var(--wbx-text)] focus:outline-none"
                                            />
                                            <button
                                              type="button"
                                              onClick={() => void handleSaveAccountAlias(entry.key, slot.slotId)}
                                              className="h-7 px-2.5 rounded-md bg-[var(--wbx-primary-solid)] text-white text-[11.5px] font-semibold inline-flex items-center gap-1 cursor-pointer"
                                            >
                                              <Check className="w-3 h-3" />
                                              <span>保存</span>
                                            </button>
                                            <button
                                              type="button"
                                              onClick={() => setEditingSlotKey('')}
                                              className="h-7 px-2 rounded-md border border-[var(--wbx-border)] bg-[var(--wbx-surface)] text-[var(--wbx-text-secondary)] text-[11.5px] cursor-pointer"
                                            >
                                              取消
                                            </button>
                                          </div>
                                        ) : (
                                          <div className="space-y-1">
                                            {/* 首行：状态点 + 账户名 + 状态标签 + 右侧固定紧凑操作 */}
                                            <div className="flex items-center justify-between gap-2.5">
                                              <div className="flex items-center gap-2 min-w-0 flex-1">
                                                <span
                                                  className={`w-1.5 h-1.5 rounded-full shrink-0 ${
                                                    slot.tone === 'ready'
                                                      ? 'bg-emerald-500 ring-3 ring-emerald-500/20'
                                                      : 'bg-amber-500 ring-3 ring-amber-500/20'
                                                  }`}
                                                  aria-hidden="true"
                                                />
                                                <span
                                                  className="text-[12.5px] font-semibold text-[var(--wbx-text)] truncate"
                                                  title={slot.displayTitle}
                                                >
                                                  {slot.displayTitle}
                                                </span>
                                                <span
                                                  className={`text-[11px] px-1.5 py-0.5 rounded font-medium shrink-0 leading-none ${
                                                    slot.tone === 'ready'
                                                      ? 'bg-[var(--wbx-success-soft)] text-[var(--wbx-success)]'
                                                      : 'bg-[var(--wbx-warn-soft)] text-[var(--wbx-warn)]'
                                                  }`}
                                                >
                                                  {slot.badgeText}
                                                </span>
                                              </div>

                                              {card.canManage && (
                                                <div className="flex items-center gap-1 shrink-0">
                                                  {supportsMultiAccount(entry.key) &&
                                                    slot.slotId !== 'active_default' && (
                                                      <button
                                                        type="button"
                                                        disabled={Boolean(pendingAction)}
                                                        onClick={() =>
                                                          void handleCheckAccountSlot(entry.key, slot)
                                                        }
                                                        title="单独检测此账户在线状态"
                                                        className="h-6.5 px-2 rounded-md border border-[var(--wbx-border)] bg-[var(--wbx-surface)] hover:bg-[var(--wbx-surface-hover)] text-[var(--wbx-text-secondary)] text-[11px] font-medium inline-flex items-center gap-1 transition cursor-pointer disabled:opacity-50 whitespace-nowrap"
                                                      >
                                                        <RefreshCw className="w-3 h-3" />
                                                        <span>检测</span>
                                                      </button>
                                                    )}

                                                  {slot.tone !== 'ready' && (
                                                    <button
                                                      type="button"
                                                      disabled={Boolean(pendingAction && pendingAction !== 'verify')}
                                                      onClick={() => void handleReloginAccountSlot(entry.key, slot)}
                                                      className="h-6.5 px-2.5 rounded-md bg-[var(--wbx-primary-solid)] hover:bg-[var(--wbx-primary-solid-hover)] text-white text-[11px] font-semibold inline-flex items-center gap-1 transition cursor-pointer disabled:opacity-50 whitespace-nowrap"
                                                    >
                                                      <LogIn className="w-3 h-3" />
                                                      <span>重新登录</span>
                                                    </button>
                                                  )}

                                                  {supportsMultiAccount(entry.key) &&
                                                    slot.slotId !== 'active_default' && (
                                                      <button
                                                        type="button"
                                                        disabled={Boolean(pendingAction && pendingAction !== 'verify')}
                                                        onClick={() => {
                                                          setEditingSlotKey(compositeKey);
                                                          setEditingAliasValue(slot.alias || slot.displayTitle);
                                                        }}
                                                        title="修改备注名"
                                                        aria-label={`修改${slot.displayTitle}备注`}
                                                        className="w-6.5 h-6.5 rounded-md text-[var(--wbx-text-subtle)] hover:text-[var(--wbx-text)] hover:bg-[var(--wbx-surface-hover)] inline-flex items-center justify-center transition cursor-pointer disabled:opacity-45"
                                                      >
                                                        <Edit3 className="w-3.5 h-3.5" />
                                                      </button>
                                                    )}

                                                  <button
                                                    type="button"
                                                    disabled={Boolean(pendingAction && pendingAction !== 'verify')}
                                                    onClick={() =>
                                                      void handleRemoveAccountSlot(entry.key, slot)
                                                    }
                                                    title={
                                                      slot.isActive
                                                        ? '退出并移除当前账户'
                                                        : '移除此驻留账户'
                                                    }
                                                    aria-label={`移除${slot.displayTitle}`}
                                                    className="w-6.5 h-6.5 rounded-md text-[var(--wbx-text-subtle)] hover:text-[var(--wbx-danger)] hover:bg-[var(--wbx-danger-soft)] inline-flex items-center justify-center transition cursor-pointer disabled:opacity-45"
                                                  >
                                                    {slot.isActive ? (
                                                      <LogOut className="w-3.5 h-3.5" />
                                                    ) : (
                                                      <Trash2 className="w-3.5 h-3.5" />
                                                    )}
                                                  </button>
                                                </div>
                                              )}
                                            </div>

                                            {/* 次行：归属组织/加密凭据等辅助信息（整齐缩进，不挤占首行） */}
                                            {slot.subtitle && (
                                              <div
                                                className="pl-3.5 text-[11.5px] text-[var(--wbx-text-muted)] truncate"
                                                title={slot.subtitle}
                                              >
                                                {slot.subtitle}
                                              </div>
                                            )}
                                          </div>
                                        )}
                                      </div>
                                    );
                                  })}

                                  {card.pendingNewAccount && card.canManage && (
                                    <div className="px-3.5 py-2.5 bg-[var(--wbx-primary-soft)] flex items-center justify-between gap-2">
                                      <span className="text-[12px] text-[var(--wbx-primary)]">
                                        等待登录新账户（已有账户已保留）
                                      </span>
                                      <div className="flex items-center gap-1.5 shrink-0">
                                        {accounts.length > 0 && (
                                          <button
                                            type="button"
                                            disabled={Boolean(pendingAction && pendingAction !== 'verify')}
                                            onClick={() => {
                                              const latestSlot =
                                                [...accounts].sort((a, b) =>
                                                  String(b.raw.updated_at || '').localeCompare(
                                                    String(a.raw.updated_at || ''),
                                                  ),
                                                )[0] || accounts[0];
                                              void handleActivateAccountSlot(entry.key, latestSlot);
                                            }}
                                            className="h-6.5 px-2.5 rounded-md border border-[var(--wbx-border)] bg-[var(--wbx-surface)] hover:bg-[var(--wbx-surface-hover)] text-[var(--wbx-text-secondary)] text-[11.5px] font-medium cursor-pointer disabled:opacity-50"
                                          >
                                            取消添加
                                          </button>
                                        )}
                                        <button
                                          type="button"
                                          disabled={Boolean(pendingAction && pendingAction !== 'verify')}
                                          onClick={() => void handleStartLogin(entry.key, true)}
                                          className="h-6.5 px-2.5 rounded-md bg-[var(--wbx-primary-solid)] hover:bg-[var(--wbx-primary-solid-hover)] text-white text-[11.5px] font-semibold cursor-pointer disabled:opacity-50"
                                        >
                                          继续登录
                                        </button>
                                      </div>
                                    </div>
                                  )}
                                </div>
                              ) : (
                                <div className="mt-3.5 rounded-xl border border-dashed border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)] px-3.5 py-2.5 flex items-center justify-between gap-2 text-[12px] text-[var(--wbx-text-muted)]">
                                  <span className="truncate">
                                    {card.canManage
                                      ? '暂未连接账户，点击右上角「登录授权」完成接入'
                                      : '由系统管理员统一维护连接，就绪后自动复用'}
                                  </span>
                                  {supportsMultiAccount(entry.key) && (
                                    <span className="text-[11px] text-[var(--wbx-text-subtle)] shrink-0">
                                      支持多账户驻留
                                    </span>
                                  )}
                                </div>
                              )}

                              {/* 子通道告警提示 */}
                              {warnProbes.length > 0 && accounts.length > 0 && (
                                <div className="mt-2.5 rounded-lg bg-[var(--wbx-warn-soft)] border border-[var(--wbx-warn-border)] px-3 py-1.5 text-[11.5px] text-[var(--wbx-warn)] flex items-center justify-between gap-2">
                                  <span className="truncate">
                                    {warnProbes.map(p => `${p.label}${p.statusText}`).join(' · ')}
                                  </span>
                                  {card.canManage && (
                                    <button
                                      type="button"
                                      disabled={Boolean(pendingAction && pendingAction !== 'verify')}
                                      onClick={() => void handleStartLogin(entry.key, true)}
                                      className="text-[var(--wbx-warn)] font-semibold hover:underline shrink-0 cursor-pointer"
                                    >
                                      去处理
                                    </button>
                                  )}
                                </div>
                              )}

                              {/* 平台操作错误提示 */}
                              {card.errorText && (
                                <div
                                  role="alert"
                                  className="mt-2.5 rounded-lg bg-[var(--wbx-danger-soft)] border border-[var(--wbx-danger-border)] px-3 py-1.5 text-[11.5px] text-[var(--wbx-danger)] flex items-center justify-between gap-2"
                                >
                                  <span>{card.errorText}</span>
                                  <button
                                    type="button"
                                    onClick={() =>
                                      setErrors(prev => {
                                        const next = { ...prev };
                                        delete next[entry.key];
                                        return next;
                                      })
                                    }
                                    className="text-[var(--wbx-danger)] shrink-0 cursor-pointer"
                                    aria-label="忽略错误提示"
                                  >
                                    <X className="w-3.5 h-3.5" />
                                  </button>
                                </div>
                              )}

                              {/* 卡片底部结构化能力与关联业务信息栏 */}
                              <div className="mt-3.5 pt-3 border-t border-[var(--wbx-border)] flex flex-wrap items-center justify-between gap-x-4 gap-y-1.5 text-[11.5px]">
                                <div
                                  className="flex items-center gap-1 min-w-0 text-[var(--wbx-text-secondary)]"
                                  title={`关联业务模块：${entry.usedByModules.join(' / ')}`}
                                >
                                  <span className="text-[var(--wbx-text-subtle)] shrink-0">关联模块：</span>
                                  <span className="font-medium text-[var(--wbx-text-secondary)] truncate">
                                    {entry.usedByModules.join(' / ')}
                                  </span>
                                </div>
                                <div className="flex items-center gap-1.5 shrink-0 text-[var(--wbx-text-muted)]">
                                  {card.probes.map((probe, idx) => (
                                    <React.Fragment key={probe.id}>
                                      {idx > 0 && (
                                        <span className="text-[var(--wbx-text-subtle)] select-none" aria-hidden="true">
                                          ·
                                        </span>
                                      )}
                                      <span
                                        className={`inline-flex items-center gap-1 whitespace-nowrap ${
                                          probe.tone === 'ready'
                                            ? 'text-[var(--wbx-success)] font-medium'
                                            : probe.tone === 'warn'
                                              ? 'text-[var(--wbx-warn)] font-medium'
                                              : 'text-[var(--wbx-text-muted)]'
                                        }`}
                                        title={`${probe.label}：${probe.statusText}`}
                                      >
                                        {(probe.tone === 'ready' || probe.tone === 'warn') && (
                                          <span
                                            className={`w-1.5 h-1.5 rounded-full shrink-0 ${
                                              probe.tone === 'ready' ? 'bg-emerald-500' : 'bg-amber-500'
                                            }`}
                                            aria-hidden="true"
                                          />
                                        )}
                                        <span>{probe.label}</span>
                                      </span>
                                    </React.Fragment>
                                  ))}
                                </div>
                              </div>
                            </div>
                          </article>
                        );
                      })}
                    </div>
                  </section>
                ))}
              </div>
            )}
          </div>
        </div>
      )}

      {/* 统一居中平台认证弹窗（与风神登录验证保持一致的视觉体系与交互体验） */}
      {!!activeDef && (
        <UnifiedPlatformAuthModal
          sourceKey={activeDef.key}
          displayName={activeDef.displayName}
          status={activeStatus}
          pending={!!pendingActions[activeDef.key]}
          errorMessage={errors[activeDef.key] || ''}
          startActionLabel="立即验证并登录"
          onClose={() => handleCloseAuthModal(activeDef.key)}
          onStartLogin={() => void handleStartLogin(activeDef.key, true, true)}
          onCredentialAction={decision => void handleCredential(decision)}
          onPasswordLogin={
            activeDef.key === 'lanorange_mdr'
              ? payload => handlePasswordLogin(activeDef.key, payload)
              : undefined
          }
          onCancelQrMode={
            activeDef.key === 'lanorange_mdr'
              ? () => {
                  void fetchPlatformAuthJson(
                    apiFetch,
                    `/api/fengshen-downloads/platform-auth/${activeDef.key}/cancel`,
                    {},
                    10000,
                  )
                    .then(next => updateStatus(activeDef.key, next))
                    .catch(() => {});
                }
              : undefined
          }
        >
          {activeStatus.state === 'waiting_login' &&
            activeStatus.session_id &&
            !activeStatus.cancelling && (
              <SourceLoginPanel
                key={activeDef.key + activeStatus.session_id}
                source={activeDef.key}
                sessionId={activeStatus.session_id}
                desktop={activeStatus}
                apiFetch={apiFetch}
              />
            )}
        </UnifiedPlatformAuthModal>
      )}
    </>
  );
}
