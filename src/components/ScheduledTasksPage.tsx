import React, { useCallback, useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  AlertTriangle,
  Archive,
  Clock,
  ExternalLink,
  History,
  Loader2,
  Pencil,
  Play,
  Plus,
  RefreshCw,
  ShieldAlert,
  Trash2,
  X,
} from 'lucide-react';
import { WorkbenchDatePicker } from './WorkbenchDatePicker';

export interface ScheduledJob {
  id: string;
  preset_key: string;
  name: string;
  description: string;
  enabled: boolean;
  schedule_type: 'monthly' | 'weekly' | 'daily';
  day_of_month: number;
  day_of_week: number;
  run_time: string;
  period_mode: 'previous_month' | 'current_month' | 'yesterday';
  city_mode: 'all' | 'custom';
  cities: string[];
  datasets: string[];
  followup_mode?: 'fulltime' | 'parttime';
  catch_up_missed: boolean;
  last_run_period: string;
  last_run_at: string;
  last_run_id: string;
  last_status: string;
  last_message: string;
  next_run_at: string;
  created_at: string;
  updated_at: string;
}

export interface ScheduleRunRecord {
  id: string;
  job_id: string;
  job_name: string;
  trigger_mode: 'scheduled' | 'catch_up' | 'manual';
  target_period: string;
  start_date: string;
  end_date: string;
  download_run_ids: string[];
  status: string;
  message: string;
  triggered_at: string;
}

export interface HistoricalBackupSummary {
  month: string;
  city_count: number;
  dataset_count: number;
  file_count: number;
  latest_at: string;
}

interface DatasetGroup {
  group: string;
  label: string;
  items: Array<{ id: string; label: string }>;
}

interface ScheduledTasksPageProps {
  apiFetch: (url: string, init?: RequestInit) => Promise<Response>;
  active: boolean;
  isAdmin: boolean;
  onNavigateHistory?: () => void;
  onToast?: (msg: string, type?: 'success' | 'error' | 'info') => void;
}

const WEEKDAY_LABELS = ['', '周一', '周二', '周三', '周四', '周五', '周六', '周日'];

const PERIOD_MODE_LABELS: Record<string, string> = {
  previous_month: '上月整月',
  current_month: '当月至今',
  yesterday: '昨日单日',
};

const TRIGGER_MODE_LABELS: Record<string, string> = {
  scheduled: '定时触发',
  catch_up: '漏跑补跑',
  manual: '手动执行',
};

function formatBeijing(iso?: string): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (!Number.isFinite(d.getTime())) return iso;
  return new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  }).format(d);
}

function formatRuleSummary(job: ScheduledJob): string {
  if (job.schedule_type === 'monthly') {
    return `每月 ${job.day_of_month} 号 ${job.run_time}`;
  }
  if (job.schedule_type === 'weekly') {
    return `每${WEEKDAY_LABELS[job.day_of_week] || '周一'} ${job.run_time}`;
  }
  return `每天 ${job.run_time}`;
}

interface JobFormDraft {
  id?: string;
  name: string;
  description: string;
  enabled: boolean;
  schedule_type: 'monthly' | 'weekly' | 'daily';
  day_of_month: number;
  day_of_week: number;
  run_time: string;
  period_mode: 'previous_month' | 'current_month' | 'yesterday';
  city_mode: 'all' | 'custom';
  cities: string[];
  datasets: string[];
  followup_mode: 'fulltime' | 'parttime';
  catch_up_missed: boolean;
}

const EMPTY_DRAFT: JobFormDraft = {
  name: '',
  description: '',
  enabled: true,
  schedule_type: 'monthly',
  day_of_month: 1,
  day_of_week: 1,
  run_time: '02:00',
  period_mode: 'previous_month',
  city_mode: 'all',
  cities: [],
  datasets: ['problem', 'payment_binding', 'abnormal_followup'],
  followup_mode: 'fulltime',
  catch_up_missed: true,
};

export function ScheduledTasksPage({
  apiFetch,
  active,
  isAdmin,
  onNavigateHistory,
  onToast,
}: ScheduledTasksPageProps) {
  const [loading, setLoading] = useState(false);
  const [canManage, setCanManage] = useState(isAdmin);
  const [jobs, setJobs] = useState<ScheduledJob[]>([]);
  const [runs, setRuns] = useState<ScheduleRunRecord[]>([]);
  const [backups, setBackups] = useState<HistoricalBackupSummary[]>([]);
  const [datasetGroups, setDatasetGroups] = useState<DatasetGroup[]>([]);
  const [availableCities, setAvailableCities] = useState<string[]>([]);
  const [busyJobId, setBusyJobId] = useState('');
  const [error, setError] = useState('');

  const [modalOpen, setModalOpen] = useState(false);
  const [draft, setDraft] = useState<JobFormDraft>(EMPTY_DRAFT);
  const [saving, setSaving] = useState(false);

  const [runModalJob, setRunModalJob] = useState<ScheduledJob | null>(null);
  const [overrideMonth, setOverrideMonth] = useState('');
  const [deleteConfirmJob, setDeleteConfirmJob] = useState<ScheduledJob | null>(null);

  const datasetLabelMap = React.useMemo(() => {
    const map: Record<string, string> = {};
    for (const g of datasetGroups) {
      for (const item of g.items) {
        map[item.id] = item.label;
      }
    }
    return map;
  }, [datasetGroups]);

  const loadData = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const [schedRes, optRes] = await Promise.all([
        apiFetch('/api/workbench/schedules'),
        apiFetch('/api/fengshen-downloads/options').catch(() => null),
      ]);
      const data = await schedRes.json();
      if (!schedRes.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : '加载定时任务失败');
      }
      setCanManage(Boolean(data.can_manage));
      setJobs(Array.isArray(data.jobs) ? data.jobs : []);
      setRuns(Array.isArray(data.runs) ? data.runs : []);
      setBackups(Array.isArray(data.backups) ? data.backups : []);
      setDatasetGroups(Array.isArray(data.dataset_groups) ? data.dataset_groups : []);
      if (optRes && optRes.ok) {
        const optData = await optRes.json().catch(() => null);
        const names = (optData?.cities || [])
          .filter((c: any) => c?.name && !c.disabled)
          .map((c: any) => String(c.name));
        setAvailableCities(names);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载定时任务失败');
    } finally {
      setLoading(false);
    }
  }, [apiFetch]);

  useEffect(() => {
    if (active) {
      void loadData();
    }
  }, [active, loadData]);

  const openCreateModal = () => {
    setDraft({ ...EMPTY_DRAFT });
    setModalOpen(true);
  };

  const openEditModal = (job: ScheduledJob) => {
    setDraft({
      id: job.id,
      name: job.name,
      description: job.description,
      enabled: job.enabled,
      schedule_type: job.schedule_type,
      day_of_month: job.day_of_month,
      day_of_week: job.day_of_week,
      run_time: job.run_time,
      period_mode: job.period_mode,
      city_mode: job.city_mode,
      cities: [...job.cities],
      datasets: [...job.datasets],
      followup_mode: job.followup_mode === 'parttime' ? 'parttime' : 'fulltime',
      catch_up_missed: job.catch_up_missed,
    });
    setModalOpen(true);
  };

  const handleSave = async () => {
    if (!draft.name.trim()) {
      onToast?.('请填写定时计划名称', 'error');
      return;
    }
    if (draft.datasets.length === 0) {
      onToast?.('请至少选择 1 项需要定时采集的资料', 'error');
      return;
    }
    if (draft.city_mode === 'custom' && draft.cities.length === 0) {
      onToast?.('自定义城市范围需至少选择 1 个城市', 'error');
      return;
    }
    setSaving(true);
    try {
      const url = draft.id ? `/api/workbench/schedules/${draft.id}` : '/api/workbench/schedules';
      const method = draft.id ? 'PUT' : 'POST';
      const res = await apiFetch(url, {
        method,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(draft),
      });
      const data = await res.json();
      if (!res.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : '保存失败');
      }
      onToast?.(draft.id ? '定时计划已更新' : '定时计划已创建', 'success');
      setModalOpen(false);
      await loadData();
    } catch (err) {
      onToast?.(err instanceof Error ? err.message : '保存定时计划失败', 'error');
    } finally {
      setSaving(false);
    }
  };

  const handleToggle = async (job: ScheduledJob) => {
    if (!canManage) return;
    setBusyJobId(job.id);
    try {
      const res = await apiFetch(`/api/workbench/schedules/${job.id}/toggle`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled: !job.enabled }),
      });
      const data = await res.json();
      if (!res.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : '切换状态失败');
      }
      onToast?.(!job.enabled ? `已启用「${job.name}」` : `已停用「${job.name}」`, 'success');
      await loadData();
    } catch (err) {
      onToast?.(err instanceof Error ? err.message : '切换失败', 'error');
    } finally {
      setBusyJobId('');
    }
  };

  const handleDelete = (job: ScheduledJob) => {
    if (!canManage) return;
    setDeleteConfirmJob(job);
  };

  const confirmDelete = async () => {
    const job = deleteConfirmJob;
    if (!canManage || !job) return;
    setBusyJobId(job.id);
    try {
      const res = await apiFetch(`/api/workbench/schedules/${job.id}`, { method: 'DELETE' });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : '删除失败');
      }
      setDeleteConfirmJob(null);
      onToast?.(`已删除「${job.name}」`, 'success');
      await loadData();
    } catch (err) {
      onToast?.(err instanceof Error ? err.message : '删除失败', 'error');
    } finally {
      setBusyJobId('');
    }
  };

  const handleRunNow = async (job: ScheduledJob, monthOverride?: string) => {
    if (!canManage) return;
    setBusyJobId(job.id);
    try {
      const res = await apiFetch(`/api/workbench/schedules/${job.id}/run`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(monthOverride ? { month: monthOverride } : {}),
      });
      const data = await res.json();
      if (!res.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : '触发失败');
      }
      onToast?.(data?.run?.message || `已提交「${job.name}」执行`, 'success');
      setRunModalJob(null);
      setOverrideMonth('');
      await loadData();
    } catch (err) {
      onToast?.(err instanceof Error ? err.message : '触发失败', 'error');
    } finally {
      setBusyJobId('');
    }
  };

  const enabledCount = jobs.filter(j => j.enabled).length;
  const totalBackupFiles = backups.reduce((sum, b) => sum + (b.file_count || 0), 0);

  return (
    <div className="w-full space-y-3.5 pb-6" data-testid="scheduled-tasks-page">
      {/* 紧凑单行顶栏：标题 + 内联指标 + 刷新 / 新建定时任务（与用户权限分配 / 全局配置一致） */}
      <div className="flex flex-wrap items-center justify-between gap-2.5 px-0.5">
        <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1 min-w-0">
          <h1 className="text-[17px] font-semibold tracking-tight text-[var(--wbx-text)] leading-none">
            定时任务
          </h1>
          <span className="hidden sm:inline-block h-3.5 w-px bg-[var(--wbx-surface-muted)] self-center" aria-hidden="true" />
          <p className="text-[12px] text-[var(--wbx-text-secondary)] tabular-nums flex flex-wrap items-center gap-x-2 gap-y-0.5">
            <span>
              已启用 <strong className="font-semibold text-[var(--wbx-text)]">{enabledCount}/{jobs.length}</strong> 条
            </span>
            <span className="text-[var(--wbx-text-subtle)]" aria-hidden="true">·</span>
            <span>
              月度备份 <strong className="font-semibold text-[var(--wbx-success)]">{backups.length}</strong> 个月（{totalBackupFiles} 份）
            </span>
            <span className="text-[var(--wbx-text-subtle)] hidden md:inline" aria-hidden="true">·</span>
            <span className="hidden md:inline text-[var(--wbx-text-muted)]">
              关机/重启漏跑自动补跑（北京时间）
            </span>
            {!canManage && (
              <>
                <span className="text-[var(--wbx-text-subtle)]" aria-hidden="true">·</span>
                <span className="inline-flex items-center gap-1 text-[var(--wbx-text-muted)]">
                  <ShieldAlert size={12} />
                  仅管理员可配置
                </span>
              </>
            )}
          </p>
        </div>

        <div className="flex items-center gap-2 shrink-0">
          <button
            type="button"
            disabled={loading}
            onClick={() => void loadData()}
            className="inline-flex items-center gap-1.5 h-8 px-2.5 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface)] hover:bg-[var(--wbx-surface-hover)] text-[12px] font-medium text-[var(--wbx-text-secondary)] transition cursor-pointer disabled:opacity-55 whitespace-nowrap shrink-0"
          >
            <RefreshCw size={13} className={loading ? 'animate-spin' : ''} />
            <span>刷新</span>
          </button>
          {canManage && (
            <button
              type="button"
              onClick={openCreateModal}
              className="inline-flex items-center gap-1.5 h-8 px-3 rounded-lg bg-[var(--wbx-primary-solid)] hover:bg-[var(--wbx-primary-solid-hover)] text-white text-[12px] font-semibold transition cursor-pointer shadow-xs whitespace-nowrap shrink-0"
            >
              <Plus size={13.5} />
              <span>新建定时任务</span>
            </button>
          )}
        </div>
      </div>

      {error && (
        <div className="rounded-lg border border-[var(--wbx-danger-border)] bg-[var(--wbx-danger-soft)] px-3.5 py-2.5 text-[12px] text-[var(--wbx-danger)]" role="alert">
          {error}
        </div>
      )}

      {/* 定时采集计划单层容器 */}
      <div className="rounded-xl border border-[var(--wbx-border)] bg-[var(--wbx-surface)] overflow-hidden">
        <div className="px-4 py-2.5 border-b border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)] flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-baseline gap-2 min-w-0">
            <h2 className="text-[13px] font-semibold text-[var(--wbx-text)]">定时采集计划</h2>
            <span className="text-[11.5px] text-[var(--wbx-text-subtle)]">
              月初自动备份全城市整月业务报表与风神核算底座，供兼职核算超期自动复用
            </span>
          </div>
          {onNavigateHistory && (
            <button
              type="button"
              className="inline-flex items-center gap-1 text-[12px] font-medium text-[var(--wbx-primary)] hover:text-[var(--wbx-primary)] hover:underline cursor-pointer whitespace-nowrap shrink-0"
              onClick={onNavigateHistory}
            >
              <span>前往任务下载查看归档成品</span>
              <ExternalLink size={12} />
            </button>
          )}
        </div>

        {loading && jobs.length === 0 ? (
          <div className="flex items-center justify-center py-12 text-[12.5px] text-[var(--wbx-text-subtle)] gap-2">
            <Loader2 size={15} className="animate-spin" />
            <span>正在加载定时任务配置…</span>
          </div>
        ) : jobs.length === 0 ? (
          <div className="py-12 px-6 text-center space-y-2">
            <p className="text-[13px] font-medium text-[var(--wbx-text)]">暂无定时采集计划</p>
            <p className="text-[12px] text-[var(--wbx-text-subtle)]">
              点击右上角「新建定时任务」配置自动周期备份计划。
            </p>
          </div>
        ) : (
          <div className="grid grid-cols-1 lg:grid-cols-2 divide-y lg:divide-y-0 lg:divide-x divide-[var(--wbx-border)]">
            {jobs.map((job, idx) => {
              const busy = busyJobId === job.id;
              return (
                <div
                  key={job.id}
                  className={`p-4 flex flex-col justify-between gap-3 transition-colors ${
                    idx >= 2 ? 'lg:border-t lg:border-[var(--wbx-border)]' : ''
                  } ${job.enabled ? 'bg-[var(--wbx-surface)]' : 'bg-[var(--wbx-surface-subtle)] opacity-85'}`}
                >
                  <div className="space-y-2.5">
                    {/* 标题行：无胶囊纯文本状态 + 右侧开关 */}
                    <div className="flex items-start justify-between gap-3">
                      <div className="min-w-0">
                        <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
                          <h3 className="text-[14px] font-semibold text-[var(--wbx-text)] leading-snug">
                            {job.name}
                          </h3>
                          <span
                            className={`text-[11.5px] font-medium ${
                              job.enabled ? 'text-[var(--wbx-success)]' : 'text-[var(--wbx-text-subtle)]'
                            }`}
                          >
                            {job.enabled ? '运行中' : '已停用'}
                          </span>
                          {job.preset_key && (
                            <>
                              <span className="text-[var(--wbx-text-subtle)] text-[11px]" aria-hidden="true">·</span>
                              <span className="text-[11.5px] text-[var(--wbx-text-subtle)]">系统预置</span>
                            </>
                          )}
                        </div>
                        {job.description && (
                          <p className="mt-1 text-[12px] text-[var(--wbx-text-secondary)] leading-relaxed">
                            {job.description}
                          </p>
                        )}
                      </div>
                      {canManage && (
                        <button
                          type="button"
                          role="switch"
                          aria-checked={job.enabled}
                          aria-label={job.enabled ? `停用定时任务 ${job.name}` : `启用定时任务 ${job.name}`}
                          disabled={busy}
                          onClick={() => void handleToggle(job)}
                          title={job.enabled ? '点击停用' : '点击启用'}
                          className={`relative inline-flex h-[18px] w-[32px] shrink-0 cursor-pointer items-center rounded-full transition-colors ${
                            job.enabled ? 'bg-[var(--wbx-primary-solid)]' : 'bg-[var(--wbx-surface-muted)]'
                          } ${busy ? 'opacity-50 cursor-not-allowed' : ''}`}
                        >
                          <span
                            className={`inline-block h-3.5 w-3.5 rounded-full bg-[var(--wbx-surface)] shadow-xs transition-transform ${
                              job.enabled ? 'translate-x-[16px]' : 'translate-x-[2px]'
                            }`}
                          />
                        </button>
                      )}
                    </div>

                    {/* 去胶囊化清爽元信息行 */}
                    <div className="space-y-1.5 text-[12px]">
                      <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[var(--wbx-text-secondary)] tabular-nums">
                        <span className="inline-flex items-center gap-1 font-medium text-[var(--wbx-text)]">
                          <Clock size={12} className="text-[var(--wbx-primary)]" />
                          {formatRuleSummary(job)}
                        </span>
                        <span className="text-[var(--wbx-text-subtle)]" aria-hidden="true">·</span>
                        <span>
                          账期：<strong className="font-medium text-[var(--wbx-text)]">{PERIOD_MODE_LABELS[job.period_mode] || job.period_mode}</strong>
                        </span>
                        <span className="text-[var(--wbx-text-subtle)]" aria-hidden="true">·</span>
                        <span>
                          {job.city_mode === 'all' ? '全部城市' : `${job.cities.length} 个指定城市`}
                        </span>
                        {job.catch_up_missed && (
                          <>
                            <span className="text-[var(--wbx-text-subtle)]" aria-hidden="true">·</span>
                            <span className="text-[var(--wbx-success)]">漏跑自动补跑</span>
                          </>
                        )}
                      </div>

                      <div className="text-[11.5px] text-[var(--wbx-text-muted)] leading-relaxed">
                        <span className="text-[var(--wbx-text-subtle)]">采集内容：</span>
                        <span>{job.datasets.map(ds => datasetLabelMap[ds] || ds).join(' · ')}</span>
                      </div>
                    </div>
                  </div>

                  {/* 底部状态与操作 */}
                  <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[var(--wbx-border)] pt-2.5 text-[11.5px]">
                    <div className="space-y-0.5 text-[var(--wbx-text-muted)] min-w-0">
                      <div>
                        下次执行：
                        <span className="font-medium text-[var(--wbx-text)] tabular-nums">
                          {job.enabled ? formatBeijing(job.next_run_at) : '已停用'}
                        </span>
                      </div>
                      {job.last_run_at && (
                        <div className="truncate max-w-xs text-[var(--wbx-text-subtle)]" title={job.last_message}>
                          最近：{formatBeijing(job.last_run_at)} · {job.last_message || job.last_status}
                        </div>
                      )}
                    </div>
                    {canManage && (
                      <div className="flex items-center gap-1.5 shrink-0">
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => {
                            setRunModalJob(job);
                            setOverrideMonth('');
                          }}
                          className="inline-flex items-center gap-1 h-7 px-2.5 rounded-md border border-[var(--wbx-border)] bg-[var(--wbx-surface)] hover:bg-[var(--wbx-surface-hover)] text-[12px] font-medium text-[var(--wbx-text)] transition cursor-pointer disabled:opacity-50 whitespace-nowrap"
                        >
                          {busy ? <Loader2 size={12} className="animate-spin" /> : <Play size={12} />}
                          <span>立即执行</span>
                        </button>
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => openEditModal(job)}
                          className="inline-flex items-center gap-1 h-7 px-2.5 rounded-md border border-[var(--wbx-border)] bg-[var(--wbx-surface)] hover:bg-[var(--wbx-surface-hover)] text-[12px] font-medium text-[var(--wbx-text-secondary)] transition cursor-pointer disabled:opacity-50 whitespace-nowrap"
                        >
                          <Pencil size={12} />
                          <span>编辑</span>
                        </button>
                        <button
                          type="button"
                          aria-label={`删除定时任务 ${job.name}`}
                          title="删除定时任务"
                          disabled={busy}
                          onClick={() => handleDelete(job)}
                          className="inline-flex items-center justify-center h-7 w-7 rounded-md border border-[var(--wbx-border)] bg-[var(--wbx-surface)] text-[var(--wbx-text-subtle)] hover:border-[var(--wbx-danger-border)] hover:bg-[var(--wbx-danger-soft)] hover:text-[var(--wbx-danger)] transition cursor-pointer disabled:opacity-50"
                        >
                          <Trash2 size={12.5} />
                        </button>
                      </div>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </div>

      {/* 底部两列：历史备份库 + 近期触发记录 */}
      <div className="grid grid-cols-1 gap-3.5 lg:grid-cols-2">
        <div className="rounded-xl border border-[var(--wbx-border)] bg-[var(--wbx-surface)] overflow-hidden">
          <div className="px-4 py-2.5 border-b border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)] flex items-center gap-2">
            <Archive size={14} className="text-[var(--wbx-success)]" />
            <h3 className="text-[13px] font-semibold text-[var(--wbx-text)]">历史月度备份索引（兼职核算自动复用库）</h3>
          </div>
          <div className="p-4">
            {backups.length > 0 ? (
              <div className="overflow-x-auto">
                <table className="w-full text-[12px]">
                  <thead>
                    <tr className="border-b border-[var(--wbx-border)] text-left text-[var(--wbx-text-muted)]">
                      <th className="py-1.5 pr-2 font-medium">业务月份</th>
                      <th className="py-1.5 px-2 font-medium">覆盖城市</th>
                      <th className="py-1.5 px-2 font-medium">资料种类</th>
                      <th className="py-1.5 px-2 font-medium">归档文件</th>
                      <th className="py-1.5 pl-2 font-medium">最近更新</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-[var(--wbx-border)] tabular-nums">
                    {backups.map(b => (
                      <tr key={b.month} className="text-[var(--wbx-text-secondary)]">
                        <td className="py-2 pr-2 font-mono font-medium text-[var(--wbx-text)]">{b.month}</td>
                        <td className="py-2 px-2">{b.city_count} 城</td>
                        <td className="py-2 px-2">{b.dataset_count} 类</td>
                        <td className="py-2 px-2">{b.file_count} 份</td>
                        <td className="py-2 pl-2 text-[var(--wbx-text-muted)]">{formatBeijing(b.latest_at)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <p className="py-6 text-center text-[12px] text-[var(--wbx-text-subtle)]">
                尚无历史备份索引；首次定时备份或下载完成后会自动登记在此，供兼职核算超期时自动复用。
              </p>
            )}
          </div>
        </div>

        <div className="rounded-xl border border-[var(--wbx-border)] bg-[var(--wbx-surface)] overflow-hidden">
          <div className="px-4 py-2.5 border-b border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)] flex items-center gap-2">
            <History size={14} className="text-[var(--wbx-primary)]" />
            <h3 className="text-[13px] font-semibold text-[var(--wbx-text)]">近期定时触发记录</h3>
          </div>
          <div className="p-4">
            {runs.length > 0 ? (
              <div className="divide-y divide-[var(--wbx-border)] max-h-64 overflow-y-auto">
                {runs.map(run => (
                  <div key={run.id} className="py-2.5 first:pt-0 last:pb-0 text-[12px]">
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex items-center gap-1.5 min-w-0">
                        <span className="font-medium text-[var(--wbx-text)] truncate">{run.job_name}</span>
                        <span className="text-[var(--wbx-text-subtle)]" aria-hidden="true">·</span>
                        <span className="text-[11.5px] text-[var(--wbx-text-muted)] shrink-0">
                          {TRIGGER_MODE_LABELS[run.trigger_mode] || run.trigger_mode}
                        </span>
                      </div>
                      <span className="shrink-0 text-[11.5px] text-[var(--wbx-text-subtle)] tabular-nums">
                        {formatBeijing(run.triggered_at)}
                      </span>
                    </div>
                    <div className="mt-1 flex items-center justify-between gap-2 text-[11.5px] text-[var(--wbx-text-muted)]">
                      <span className="truncate">{run.message}</span>
                      <span
                        className={`shrink-0 font-medium ${
                          run.status === 'error'
                            ? 'text-[var(--wbx-danger)]'
                            : run.status === 'partial'
                              ? 'text-[var(--wbx-warn)]'
                              : 'text-[var(--wbx-success)]'
                        }`}
                      >
                        {run.status === 'queued'
                          ? '已入队'
                          : run.status === 'error'
                            ? '失败'
                            : run.status === 'partial'
                              ? '部分异常'
                              : run.status}
                      </span>
                    </div>
                  </div>
                ))}
              </div>
            ) : (
              <p className="py-6 text-center text-[12px] text-[var(--wbx-text-subtle)]">
                暂无定时触发记录；到达预定时间或点击「立即执行」后将在此记录。
              </p>
            )}
          </div>
        </div>
      </div>

      {/* 手动立即执行 / 补跑指定月份弹窗 */}
      {runModalJob &&
        createPortal(
          <div
            className="fixed inset-0 z-[1000] flex items-center justify-center bg-[var(--wbx-backdrop)] backdrop-blur-[2px] p-4"
            role="dialog"
            aria-modal="true"
            aria-label={`立即执行 ${runModalJob.name}`}
            onClick={() => setRunModalJob(null)}
          >
            <div
              className="w-full max-w-md rounded-2xl border border-[var(--wbx-border)] bg-[var(--wbx-surface)] shadow-xl overflow-hidden"
              onClick={e => e.stopPropagation()}
            >
              <div className="px-5 py-3.5 border-b border-[var(--wbx-border)] flex items-center justify-between">
                <h3 className="text-[14.5px] font-semibold text-[var(--wbx-text)]">
                  立即执行：{runModalJob.name}
                </h3>
                <button
                  type="button"
                  aria-label="关闭弹窗"
                  onClick={() => setRunModalJob(null)}
                  className="p-1 rounded-lg text-[var(--wbx-text-subtle)] hover:bg-[var(--wbx-surface-hover)] hover:text-[var(--wbx-text-secondary)] cursor-pointer"
                >
                  <X size={16} />
                </button>
              </div>
              <div className="px-5 py-4 space-y-3 text-[12px] text-[var(--wbx-text-secondary)]">
                <p className="leading-relaxed">
                  留空则按计划默认口径（
                  <strong className="text-[var(--wbx-text)]">
                    {PERIOD_MODE_LABELS[runModalJob.period_mode]}
                  </strong>
                  ）立即执行；也可指定任意历史月份手动补跑备份：
                </p>
                <div className="block space-y-1.5">
                  <span className="block font-medium text-[var(--wbx-text-secondary)]">指定补跑月份（可选，如 2026-11）</span>
                  <WorkbenchDatePicker
                    mode="month"
                    allowClear
                    placeholder="留空按默认口径，或点击选择月份"
                    ariaLabel="指定补跑月份"
                    value={overrideMonth}
                    onChange={next => setOverrideMonth(next)}
                  />
                </div>
              </div>
              <div className="px-5 py-3 border-t border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)] flex justify-end gap-2">
                <button
                  type="button"
                  className="h-8 px-3.5 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface)] text-[12px] font-medium text-[var(--wbx-text-secondary)] hover:bg-[var(--wbx-surface-hover)] cursor-pointer"
                  onClick={() => setRunModalJob(null)}
                >
                  取消
                </button>
                <button
                  type="button"
                  className="inline-flex items-center gap-1.5 h-8 px-3.5 rounded-lg bg-[var(--wbx-primary-solid)] hover:bg-[var(--wbx-primary-solid-hover)] text-white text-[12px] font-semibold transition cursor-pointer disabled:opacity-55"
                  disabled={busyJobId === runModalJob.id}
                  onClick={() => void handleRunNow(runModalJob, overrideMonth || undefined)}
                >
                  {busyJobId === runModalJob.id ? (
                    <Loader2 size={12} className="animate-spin" />
                  ) : (
                    <Play size={12} />
                  )}
                  <span>{overrideMonth ? `补跑 ${overrideMonth} 整月` : '按默认口径立即执行'}</span>
                </button>
              </div>
            </div>
          </div>,
          document.body,
        )}

      {/* 新建 / 编辑定时计划弹窗 */}
      {modalOpen &&
        createPortal(
          <div
            className="fixed inset-0 z-[1000] flex items-center justify-center bg-[var(--wbx-backdrop)] backdrop-blur-[2px] p-4"
            role="dialog"
            aria-modal="true"
            aria-label={draft.id ? '编辑定时采集计划' : '新建定时采集计划'}
            onClick={() => setModalOpen(false)}
          >
            <div
              className="w-full max-w-2xl max-h-[88vh] flex flex-col rounded-2xl border border-[var(--wbx-border)] bg-[var(--wbx-surface)] shadow-xl overflow-hidden"
              onClick={e => e.stopPropagation()}
            >
              <div className="px-5 py-3.5 border-b border-[var(--wbx-border)] flex items-center justify-between shrink-0">
                <h3 className="text-[14.5px] font-semibold text-[var(--wbx-text)]">
                  {draft.id ? '编辑定时采集计划' : '新建定时采集计划'}
                </h3>
                <button
                  type="button"
                  aria-label="关闭弹窗"
                  onClick={() => setModalOpen(false)}
                  className="p-1 rounded-lg text-[var(--wbx-text-subtle)] hover:bg-[var(--wbx-surface-hover)] hover:text-[var(--wbx-text-secondary)] cursor-pointer"
                >
                  <X size={16} />
                </button>
              </div>

              <div className="px-5 py-4 overflow-y-auto grid grid-cols-1 gap-3 sm:grid-cols-2 text-[12px]">
                <label className="space-y-1 sm:col-span-2">
                  <span className="font-medium text-[var(--wbx-text-secondary)]">
                    计划名称 <span className="text-[var(--wbx-danger)]">*</span>
                  </span>
                  <input
                    type="text"
                    maxLength={60}
                    value={draft.name}
                    onChange={e => setDraft(prev => ({ ...prev, name: e.target.value }))}
                    placeholder="例如：月初上月整月问题单与支付绑定备份"
                    className="w-full h-9 rounded-lg border border-[var(--wbx-border)] px-3 text-[12.5px] text-[var(--wbx-text)] focus:border-[var(--wbx-primary)] focus:outline-none focus:ring-2 focus:ring-[var(--wbx-primary-soft)]"
                  />
                </label>

                <label className="space-y-1 sm:col-span-2">
                  <span className="font-medium text-[var(--wbx-text-secondary)]">说明备注</span>
                  <input
                    type="text"
                    maxLength={200}
                    value={draft.description}
                    onChange={e => setDraft(prev => ({ ...prev, description: e.target.value }))}
                    placeholder="说明该计划的用途与覆盖范围"
                    className="w-full h-9 rounded-lg border border-[var(--wbx-border)] px-3 text-[12.5px] text-[var(--wbx-text)] focus:border-[var(--wbx-primary)] focus:outline-none focus:ring-2 focus:ring-[var(--wbx-primary-soft)]"
                  />
                </label>

                <label className="space-y-1">
                  <span className="font-medium text-[var(--wbx-text-secondary)]">执行频率</span>
                  <select
                    value={draft.schedule_type}
                    onChange={e => setDraft(prev => ({ ...prev, schedule_type: e.target.value as any }))}
                    className="w-full h-9 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface)] px-3 text-[12.5px] text-[var(--wbx-text)] focus:border-[var(--wbx-primary)] focus:outline-none focus:ring-2 focus:ring-[var(--wbx-primary-soft)]"
                  >
                    <option value="monthly">每月一次（推荐月初备份）</option>
                    <option value="weekly">每周一次</option>
                    <option value="daily">每天一次</option>
                  </select>
                </label>

                {draft.schedule_type === 'monthly' && (
                  <label className="space-y-1">
                    <span className="font-medium text-[var(--wbx-text-secondary)]">每月执行日期（1~28 号）</span>
                    <select
                      value={draft.day_of_month}
                      onChange={e => setDraft(prev => ({ ...prev, day_of_month: Number(e.target.value) }))}
                      className="w-full h-9 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface)] px-3 text-[12.5px] text-[var(--wbx-text)] focus:border-[var(--wbx-primary)] focus:outline-none focus:ring-2 focus:ring-[var(--wbx-primary-soft)]"
                    >
                      {Array.from({ length: 28 }, (_, i) => i + 1).map(day => (
                        <option key={day} value={day}>
                          每月 {day} 号
                        </option>
                      ))}
                    </select>
                  </label>
                )}

                {draft.schedule_type === 'weekly' && (
                  <label className="space-y-1">
                    <span className="font-medium text-[var(--wbx-text-secondary)]">每周执行日</span>
                    <select
                      value={draft.day_of_week}
                      onChange={e => setDraft(prev => ({ ...prev, day_of_week: Number(e.target.value) }))}
                      className="w-full h-9 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface)] px-3 text-[12.5px] text-[var(--wbx-text)] focus:border-[var(--wbx-primary)] focus:outline-none focus:ring-2 focus:ring-[var(--wbx-primary-soft)]"
                    >
                      {[1, 2, 3, 4, 5, 6, 7].map(d => (
                        <option key={d} value={d}>
                          每{WEEKDAY_LABELS[d]}
                        </option>
                      ))}
                    </select>
                  </label>
                )}

                <label className="space-y-1">
                  <span className="font-medium text-[var(--wbx-text-secondary)]">具体执行时间（北京时间）</span>
                  <input
                    type="time"
                    value={draft.run_time}
                    onChange={e => setDraft(prev => ({ ...prev, run_time: e.target.value || '02:00' }))}
                    className="w-full h-9 rounded-lg border border-[var(--wbx-border)] px-3 text-[12.5px] text-[var(--wbx-text)] focus:border-[var(--wbx-primary)] focus:outline-none focus:ring-2 focus:ring-[var(--wbx-primary-soft)]"
                  />
                </label>

                <label className="space-y-1">
                  <span className="font-medium text-[var(--wbx-text-secondary)]">业务账期口径</span>
                  <select
                    value={draft.period_mode}
                    onChange={e => setDraft(prev => ({ ...prev, period_mode: e.target.value as any }))}
                    className="w-full h-9 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface)] px-3 text-[12.5px] text-[var(--wbx-text)] focus:border-[var(--wbx-primary)] focus:outline-none focus:ring-2 focus:ring-[var(--wbx-primary-soft)]"
                  >
                    <option value="previous_month">上月整月（如 12 月 1 号抓 11 月整月）</option>
                    <option value="current_month">当月 1 号至今</option>
                    <option value="yesterday">昨日单日</option>
                  </select>
                </label>

                <div className="space-y-1.5 sm:col-span-2">
                  <span className="font-medium text-[var(--wbx-text-secondary)]">城市范围</span>
                  <div className="flex flex-wrap items-center gap-4">
                    <label className="inline-flex items-center gap-1.5 cursor-pointer">
                      <input
                        type="radio"
                        checked={draft.city_mode === 'all'}
                        onChange={() => setDraft(prev => ({ ...prev, city_mode: 'all' }))}
                      />
                      <span>全部有效城市（自动跟随最新城市目录）</span>
                    </label>
                    <label className="inline-flex items-center gap-1.5 cursor-pointer">
                      <input
                        type="radio"
                        checked={draft.city_mode === 'custom'}
                        onChange={() => setDraft(prev => ({ ...prev, city_mode: 'custom' }))}
                      />
                      <span>自定义指定城市</span>
                    </label>
                  </div>
                  {draft.city_mode === 'custom' && availableCities.length > 0 && (
                    <div className="mt-2 flex flex-wrap gap-1.5 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)] p-2.5">
                      {availableCities.map(city => {
                        const checked = draft.cities.includes(city);
                        return (
                          <button
                            key={city}
                            type="button"
                            onClick={() =>
                              setDraft(prev => ({
                                ...prev,
                                cities: checked
                                  ? prev.cities.filter(c => c !== city)
                                  : [...prev.cities, city],
                              }))
                            }
                            className={`rounded-md px-2.5 py-1 text-[11.5px] border transition-colors cursor-pointer ${
                              checked
                                ? 'border-[var(--wbx-primary)] bg-[var(--wbx-primary-soft)] text-[var(--wbx-primary)] font-medium'
                                : 'border-[var(--wbx-border)] bg-[var(--wbx-surface)] text-[var(--wbx-text-secondary)] hover:border-[var(--wbx-border-strong)]'
                            }`}
                          >
                            {city}
                          </button>
                        );
                      })}
                    </div>
                  )}
                </div>

                <div className="space-y-2 sm:col-span-2">
                  <span className="font-medium text-[var(--wbx-text-secondary)]">
                    需要定时采集的资料项 <span className="text-[var(--wbx-danger)]">*</span>（已选 {draft.datasets.length} 项）
                  </span>
                  <div className="space-y-2.5 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)] p-3">
                    {datasetGroups.map(group => (
                      <div key={group.group} className="space-y-1.5">
                        <div className="text-[11.5px] font-medium text-[var(--wbx-text-muted)]">{group.label}</div>
                        <div className="flex flex-wrap gap-1.5">
                          {group.items.map(item => {
                            const checked = draft.datasets.includes(item.id);
                            return (
                              <button
                                key={item.id}
                                type="button"
                                onClick={() =>
                                  setDraft(prev => ({
                                    ...prev,
                                    datasets: checked
                                      ? prev.datasets.filter(d => d !== item.id)
                                      : [...prev.datasets, item.id],
                                  }))
                                }
                                className={`rounded-md px-2.5 py-1 text-[11.5px] border transition-colors cursor-pointer ${
                                  checked
                                    ? 'border-[var(--wbx-primary)] bg-[var(--wbx-primary-soft)] text-[var(--wbx-primary)] font-medium'
                                    : 'border-[var(--wbx-border)] bg-[var(--wbx-surface)] text-[var(--wbx-text-secondary)] hover:border-[var(--wbx-border-strong)]'
                                }`}
                              >
                                {item.label}
                              </button>
                            );
                          })}
                        </div>
                      </div>
                    ))}
                  </div>
                </div>

                {draft.datasets.includes('abnormal_followup') && (
                  <div className="space-y-1.5 sm:col-span-2">
                    <span className="font-medium text-[var(--wbx-text-secondary)]">异常跟进分析模式</span>
                    <div className="flex flex-wrap items-center gap-4">
                      <label className="inline-flex items-center gap-1.5 cursor-pointer">
                        <input
                          type="radio"
                          checked={draft.followup_mode === 'fulltime'}
                          onChange={() => setDraft(prev => ({ ...prev, followup_mode: 'fulltime' }))}
                        />
                        <span>全职（完整异常跟进，采集全部 5 项关联资料）</span>
                      </label>
                      <label className="inline-flex items-center gap-1.5 cursor-pointer">
                        <input
                          type="radio"
                          checked={draft.followup_mode === 'parttime'}
                          onChange={() => setDraft(prev => ({ ...prev, followup_mode: 'parttime' }))}
                        />
                        <span>兼职（仅分析发薪未绑与兼职无单价，不下载 UB 账单与物资租用）</span>
                      </label>
                    </div>
                  </div>
                )}

                <div className="flex flex-wrap items-center gap-5 sm:col-span-2 pt-1">
                  <label className="inline-flex items-center gap-1.5 cursor-pointer text-[var(--wbx-text-secondary)]">
                    <input
                      type="checkbox"
                      checked={draft.enabled}
                      onChange={e => setDraft(prev => ({ ...prev, enabled: e.target.checked }))}
                    />
                    <span>立即启用此定时计划</span>
                  </label>
                  <label className="inline-flex items-center gap-1.5 cursor-pointer text-[var(--wbx-text-secondary)]">
                    <input
                      type="checkbox"
                      checked={draft.catch_up_missed}
                      onChange={e => setDraft(prev => ({ ...prev, catch_up_missed: e.target.checked }))}
                    />
                    <span>关机/重启错过时间后自动补跑当期任务</span>
                  </label>
                </div>
              </div>

              <div className="px-5 py-3 border-t border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)] flex justify-end gap-2 shrink-0">
                <button
                  type="button"
                  className="h-8 px-3.5 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface)] text-[12px] font-medium text-[var(--wbx-text-secondary)] hover:bg-[var(--wbx-surface-hover)] cursor-pointer"
                  onClick={() => setModalOpen(false)}
                >
                  取消
                </button>
                <button
                  type="button"
                  className="inline-flex items-center gap-1.5 h-8 px-4 rounded-lg bg-[var(--wbx-primary-solid)] hover:bg-[var(--wbx-primary-solid-hover)] text-white text-[12px] font-semibold transition cursor-pointer disabled:opacity-55"
                  disabled={saving}
                  onClick={() => void handleSave()}
                >
                  {saving && <Loader2 size={12} className="animate-spin" />}
                  <span>{draft.id ? '保存修改' : '创建计划'}</span>
                </button>
              </div>
            </div>
          </div>,
          document.body,
        )}

      {/* 删除定时任务确认弹窗（替换原生 window.confirm） */}
      {deleteConfirmJob &&
        createPortal(
          <div
            className="fixed inset-0 z-[1000] flex items-center justify-center bg-[var(--wbx-backdrop)] backdrop-blur-[2px] p-4"
            role="dialog"
            aria-modal="true"
            aria-label="确认删除定时任务"
            onClick={() => {
              if (busyJobId !== deleteConfirmJob.id) setDeleteConfirmJob(null);
            }}
          >
            <div
              className="w-full max-w-[400px] rounded-2xl bg-[var(--wbx-surface)] border border-[var(--wbx-border)] shadow-xl overflow-hidden"
              onClick={e => e.stopPropagation()}
            >
              <div className="px-5 pt-5 pb-4 flex items-start gap-3">
                <div className="w-9 h-9 rounded-xl bg-[var(--wbx-danger-soft)] border border-[var(--wbx-danger-border)] text-[var(--wbx-danger)] flex items-center justify-center shrink-0">
                  <AlertTriangle className="w-4.5 h-4.5" />
                </div>
                <div className="min-w-0">
                  <h3 className="text-[14.5px] font-semibold text-[var(--wbx-text)]">
                    删除定时任务「{deleteConfirmJob.name}」？
                  </h3>
                  <p className="text-[12px] text-[var(--wbx-text-muted)] leading-relaxed mt-1">
                    删除后该定时计划将停止自动调度，但不会删除已归档的历史备份文件。
                  </p>
                </div>
              </div>
              <div className="px-5 py-3 border-t border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)] flex items-center justify-end gap-2">
                <button
                  type="button"
                  disabled={busyJobId === deleteConfirmJob.id}
                  onClick={() => setDeleteConfirmJob(null)}
                  className="h-8 px-3.5 rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface)] text-[12px] font-medium text-[var(--wbx-text-secondary)] hover:bg-[var(--wbx-surface-hover)] cursor-pointer disabled:opacity-50"
                >
                  取消
                </button>
                <button
                  type="button"
                  disabled={busyJobId === deleteConfirmJob.id}
                  onClick={() => void confirmDelete()}
                  className="h-8 px-4 rounded-lg bg-rose-600 hover:bg-rose-700 text-white text-[12px] font-semibold transition cursor-pointer disabled:opacity-55"
                >
                  {busyJobId === deleteConfirmJob.id ? '删除中…' : '确认删除'}
                </button>
              </div>
            </div>
          </div>,
          document.body,
        )}
    </div>
  );
}
