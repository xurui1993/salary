import React, { useCallback, useEffect, useState } from 'react';
import {
  Archive,
  CalendarClock,
  CheckCircle2,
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

  const handleDelete = async (job: ScheduledJob) => {
    if (!canManage) return;
    if (!window.confirm(`确定删除定时任务「${job.name}」吗？（不会删除已归档的历史备份文件）`)) {
      return;
    }
    setBusyJobId(job.id);
    try {
      const res = await apiFetch(`/api/workbench/schedules/${job.id}`, { method: 'DELETE' });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : '删除失败');
      }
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
    <div className="w-full space-y-4 pb-8" data-testid="scheduled-tasks-page">
      {/* 顶部栏 */}
      <div className="rounded-xl border border-slate-200 bg-white p-4 sm:p-5 shadow-xs">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="space-y-1">
            <div className="flex items-center gap-2">
              <CalendarClock size={18} className="text-sky-600" />
              <h2 className="text-base font-semibold text-slate-900">定时任务与月度历史备份</h2>
              {!canManage && (
                <span className="inline-flex items-center gap-1 rounded-full bg-slate-100 px-2 py-0.5 text-[11px] text-slate-600">
                  <ShieldAlert size={11} />
                  仅管理员可配置
                </span>
              )}
            </div>
            <p className="text-xs text-slate-500">
              月初自动备份全城市整月业务报表与风神核算底座，避免风神 2 个月窗口过期；兼职核算遇超期或抓取失败时自动复用本地历史备份。
            </p>
          </div>
          <div className="flex items-center gap-2">
            <button
              type="button"
              className="wbx-btn wbx-btn--sm"
              disabled={loading}
              onClick={() => void loadData()}
            >
              <RefreshCw size={13} className={loading ? 'animate-spin' : ''} />
              <span>刷新</span>
            </button>
            {canManage && (
              <button
                type="button"
                className="wbx-btn wbx-btn--sm wbx-btn--primary"
                onClick={openCreateModal}
              >
                <Plus size={13.5} />
                <span>新建定时任务</span>
              </button>
            )}
          </div>
        </div>

        {/* 3 项关键状态指标 */}
        <div className="mt-4 grid grid-cols-1 gap-2.5 sm:grid-cols-3">
          <div className="rounded-lg border border-slate-200/80 bg-slate-50/70 px-3.5 py-2.5">
            <div className="text-[11px] text-slate-500">已启用定时计划</div>
            <div className="mt-1 flex items-baseline gap-1.5 tabular-nums">
              <span className="text-lg font-semibold text-slate-900">{enabledCount}</span>
              <span className="text-xs text-slate-500">/ {jobs.length} 条</span>
            </div>
          </div>
          <div className="rounded-lg border border-slate-200/80 bg-slate-50/70 px-3.5 py-2.5">
            <div className="text-[11px] text-slate-500">历史月度备份库</div>
            <div className="mt-1 flex items-baseline gap-1.5 tabular-nums">
              <span className="text-lg font-semibold text-emerald-700">{backups.length}</span>
              <span className="text-xs text-slate-500">个月 · {totalBackupFiles} 份归档文件</span>
            </div>
          </div>
          <div className="rounded-lg border border-slate-200/80 bg-slate-50/70 px-3.5 py-2.5">
            <div className="text-[11px] text-slate-500">调度保障策略</div>
            <div className="mt-1 flex items-center gap-1.5 text-xs font-medium text-sky-700">
              <CheckCircle2 size={13.5} />
              <span>关机/重启漏跑自动补跑 · 北京时间</span>
            </div>
          </div>
        </div>
      </div>

      {error && (
        <div className="rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-700" role="alert">
          {error}
        </div>
      )}

      {/* 定时采集计划列表 */}
      <div className="space-y-3">
        <div className="flex items-center justify-between">
          <h3 className="text-sm font-semibold text-slate-800">定时采集计划</h3>
          {onNavigateHistory && (
            <button
              type="button"
              className="inline-flex items-center gap-1 text-xs text-sky-700 hover:text-sky-800"
              onClick={onNavigateHistory}
            >
              <span>前往任务下载查看归档成品</span>
              <ExternalLink size={12} />
            </button>
          )}
        </div>

        {loading && jobs.length === 0 ? (
          <div className="flex items-center justify-center rounded-xl border border-slate-200 bg-white py-12 text-xs text-slate-500 gap-2">
            <Loader2 size={15} className="animate-spin" />
            <span>正在加载定时任务配置…</span>
          </div>
        ) : (
          <div className="grid grid-cols-1 gap-3 lg:grid-cols-2">
            {jobs.map(job => {
              const busy = busyJobId === job.id;
              return (
                <div
                  key={job.id}
                  className={`rounded-xl border bg-white p-4 shadow-xs transition-colors ${
                    job.enabled ? 'border-slate-200' : 'border-slate-200/70 bg-slate-50/50 opacity-85'
                  }`}
                >
                  <div className="flex items-start justify-between gap-3">
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-2">
                        <h4 className="text-sm font-semibold text-slate-900">{job.name}</h4>
                        {job.preset_key && (
                          <span className="rounded bg-sky-50 px-1.5 py-0.5 text-[10.5px] font-medium text-sky-700 border border-sky-200/80">
                            系统预置
                          </span>
                        )}
                        <span
                          className={`rounded px-1.5 py-0.5 text-[10.5px] font-medium ${
                            job.enabled
                              ? 'bg-emerald-50 text-emerald-700 border border-emerald-200/80'
                              : 'bg-slate-100 text-slate-500 border border-slate-200'
                          }`}
                        >
                          {job.enabled ? '运行中' : '已停用'}
                        </span>
                      </div>
                      {job.description && (
                        <p className="mt-1 text-xs text-slate-500 leading-relaxed">{job.description}</p>
                      )}
                    </div>
                    {canManage && (
                      <button
                        type="button"
                        role="switch"
                        aria-checked={job.enabled}
                        disabled={busy}
                        onClick={() => void handleToggle(job)}
                        title={job.enabled ? '点击停用' : '点击启用'}
                        className={`relative inline-flex h-5 w-9 shrink-0 cursor-pointer items-center rounded-full transition-colors ${
                          job.enabled ? 'bg-sky-600' : 'bg-slate-300'
                        }`}
                      >
                        <span
                          className={`inline-block h-3.5 w-3.5 transform rounded-full bg-white shadow transition-transform ${
                            job.enabled ? 'translate-x-4.5' : 'translate-x-1'
                          }`}
                        />
                      </button>
                    )}
                  </div>

                  {/* 规则标签 */}
                  <div className="mt-3 flex flex-wrap gap-1.5 text-[11.5px]">
                    <span className="inline-flex items-center gap-1 rounded-md bg-slate-100 px-2 py-0.5 text-slate-700 font-medium">
                      <Clock size={11.5} className="text-sky-600" />
                      {formatRuleSummary(job)}
                    </span>
                    <span className="rounded-md bg-amber-50 px-2 py-0.5 text-amber-800 border border-amber-200/70">
                      账期：{PERIOD_MODE_LABELS[job.period_mode] || job.period_mode}
                    </span>
                    <span className="rounded-md bg-slate-100 px-2 py-0.5 text-slate-700">
                      城市：{job.city_mode === 'all' ? '全部城市' : `${job.cities.length} 个指定城市`}
                    </span>
                    {job.catch_up_missed && (
                      <span className="rounded-md bg-emerald-50 px-2 py-0.5 text-emerald-700 border border-emerald-200/70">
                        漏跑自动补跑
                      </span>
                    )}
                  </div>

                  {/* 资料项列表 */}
                  <div className="mt-2.5 flex flex-wrap gap-1">
                    {job.datasets.map(ds => (
                      <span
                        key={ds}
                        className="rounded border border-slate-200 bg-slate-50 px-1.5 py-0.5 text-[11px] text-slate-700"
                      >
                        {datasetLabelMap[ds] || ds}
                      </span>
                    ))}
                  </div>

                  {/* 底部状态与操作 */}
                  <div className="mt-3.5 flex flex-wrap items-center justify-between gap-2 border-t border-slate-100 pt-2.5 text-xs">
                    <div className="space-y-0.5 text-[11.5px] text-slate-500">
                      <div>
                        下次执行：<span className="font-medium text-slate-700 tabular-nums">{job.enabled ? formatBeijing(job.next_run_at) : '已停用'}</span>
                      </div>
                      {job.last_run_at && (
                        <div className="truncate max-w-xs" title={job.last_message}>
                          最近：{formatBeijing(job.last_run_at)} · {job.last_message || job.last_status}
                        </div>
                      )}
                    </div>
                    {canManage && (
                      <div className="flex items-center gap-1.5">
                        <button
                          type="button"
                          className="wbx-btn wbx-btn--sm"
                          disabled={busy}
                          onClick={() => {
                            setRunModalJob(job);
                            setOverrideMonth('');
                          }}
                        >
                          {busy ? <Loader2 size={12} className="animate-spin" /> : <Play size={12} />}
                          <span>立即执行</span>
                        </button>
                        <button
                          type="button"
                          className="wbx-btn wbx-btn--sm"
                          disabled={busy}
                          onClick={() => openEditModal(job)}
                        >
                          <Pencil size={12} />
                          <span>编辑</span>
                        </button>
                        <button
                          type="button"
                          className="wbx-btn wbx-btn--sm text-rose-600 hover:bg-rose-50"
                          disabled={busy}
                          onClick={() => void handleDelete(job)}
                        >
                          <Trash2 size={12} />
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
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-xs">
          <div className="flex items-center gap-2 mb-3">
            <Archive size={15} className="text-emerald-600" />
            <h3 className="text-sm font-semibold text-slate-800">历史月度备份索引（兼职核算自动复用库）</h3>
          </div>
          {backups.length > 0 ? (
            <div className="overflow-x-auto">
              <table className="w-full text-xs">
                <thead>
                  <tr className="border-b border-slate-200 text-left text-slate-500">
                    <th className="py-1.5 pr-2 font-medium">业务月份</th>
                    <th className="py-1.5 px-2 font-medium">覆盖城市</th>
                    <th className="py-1.5 px-2 font-medium">资料种类</th>
                    <th className="py-1.5 px-2 font-medium">归档文件</th>
                    <th className="py-1.5 pl-2 font-medium">最近更新</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100 tabular-nums">
                  {backups.map(b => (
                    <tr key={b.month} className="text-slate-700">
                      <td className="py-2 pr-2 font-mono font-medium text-slate-900">{b.month}</td>
                      <td className="py-2 px-2">{b.city_count} 城</td>
                      <td className="py-2 px-2">{b.dataset_count} 类</td>
                      <td className="py-2 px-2">{b.file_count} 份</td>
                      <td className="py-2 pl-2 text-slate-500">{formatBeijing(b.latest_at)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <p className="py-6 text-center text-xs text-slate-400">
              尚无历史备份索引；首次定时备份或下载完成后会自动登记在此，供兼职核算超期时自动复用。
            </p>
          )}
        </div>

        <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-xs">
          <div className="flex items-center gap-2 mb-3">
            <History size={15} className="text-sky-600" />
            <h3 className="text-sm font-semibold text-slate-800">近期定时触发记录</h3>
          </div>
          {runs.length > 0 ? (
            <div className="space-y-2 max-h-64 overflow-y-auto">
              {runs.map(run => (
                <div
                  key={run.id}
                  className="rounded-lg border border-slate-200/80 bg-slate-50/60 px-3 py-2 text-xs"
                >
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-1.5 min-w-0">
                      <span className="font-medium text-slate-800 truncate">{run.job_name}</span>
                      <span className="rounded bg-white px-1.5 py-0.5 text-[10.5px] text-slate-600 border border-slate-200">
                        {TRIGGER_MODE_LABELS[run.trigger_mode] || run.trigger_mode}
                      </span>
                    </div>
                    <span className="shrink-0 text-[11px] text-slate-400 tabular-nums">
                      {formatBeijing(run.triggered_at)}
                    </span>
                  </div>
                  <div className="mt-1 flex items-center justify-between gap-2 text-[11.5px] text-slate-600">
                    <span className="truncate">{run.message}</span>
                    <span
                      className={`shrink-0 rounded px-1.5 py-0.5 text-[10.5px] ${
                        run.status === 'error'
                          ? 'bg-rose-50 text-rose-700'
                          : run.status === 'partial'
                            ? 'bg-amber-50 text-amber-700'
                            : 'bg-emerald-50 text-emerald-700'
                      }`}
                    >
                      {run.status === 'queued' ? '已入队' : run.status === 'error' ? '失败' : run.status === 'partial' ? '部分异常' : run.status}
                    </span>
                  </div>
                </div>
              ))}
            </div>
          ) : (
            <p className="py-6 text-center text-xs text-slate-400">
              暂无定时触发记录；到达预定时间或点击「立即执行」后将在此记录。
            </p>
          )}
        </div>
      </div>

      {/* 手动立即执行 / 补跑指定月份弹窗 */}
      {runModalJob && (
        <div
          className="wb-modal-backdrop"
          role="dialog"
          aria-modal="true"
          onClick={() => setRunModalJob(null)}
        >
          <div
            className="w-full max-w-md rounded-xl bg-white p-5 shadow-xl space-y-4"
            onClick={e => e.stopPropagation()}
          >
            <div className="flex items-center justify-between">
              <h3 className="text-sm font-semibold text-slate-900">立即执行：{runModalJob.name}</h3>
              <button type="button" onClick={() => setRunModalJob(null)} className="text-slate-400 hover:text-slate-600">
                <X size={16} />
              </button>
            </div>
            <div className="space-y-2 text-xs text-slate-600">
              <p>留空则按计划默认口径（<strong>{PERIOD_MODE_LABELS[runModalJob.period_mode]}</strong>）立即执行；也可指定任意历史月份手动补跑备份：</p>
              <label className="block space-y-1">
                <span className="font-medium text-slate-700">指定补跑月份（可选，如 2026-11）</span>
                <input
                  type="month"
                  value={overrideMonth}
                  onChange={e => setOverrideMonth(e.target.value)}
                  className="w-full rounded-lg border border-slate-300 px-3 py-2 text-xs focus:border-sky-500 focus:outline-none"
                />
              </label>
            </div>
            <div className="flex justify-end gap-2 pt-2">
              <button type="button" className="wbx-btn wbx-btn--sm" onClick={() => setRunModalJob(null)}>
                取消
              </button>
              <button
                type="button"
                className="wbx-btn wbx-btn--sm wbx-btn--primary"
                disabled={busyJobId === runModalJob.id}
                onClick={() => void handleRunNow(runModalJob, overrideMonth || undefined)}
              >
                {busyJobId === runModalJob.id ? <Loader2 size={12} className="animate-spin" /> : <Play size={12} />}
                <span>{overrideMonth ? `补跑 ${overrideMonth} 整月` : '按默认口径立即执行'}</span>
              </button>
            </div>
          </div>
        </div>
      )}

      {/* 新建 / 编辑定时计划弹窗 */}
      {modalOpen && (
        <div
          className="wb-modal-backdrop"
          role="dialog"
          aria-modal="true"
          onClick={() => setModalOpen(false)}
        >
          <div
            className="w-full max-w-2xl max-h-[88vh] overflow-y-auto rounded-xl bg-white p-5 shadow-xl space-y-4"
            onClick={e => e.stopPropagation()}
          >
            <div className="flex items-center justify-between border-b border-slate-100 pb-3">
              <h3 className="text-sm font-semibold text-slate-900">
                {draft.id ? '编辑定时采集计划' : '新建定时采集计划'}
              </h3>
              <button type="button" onClick={() => setModalOpen(false)} className="text-slate-400 hover:text-slate-600">
                <X size={16} />
              </button>
            </div>

            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 text-xs">
              <label className="space-y-1 sm:col-span-2">
                <span className="font-medium text-slate-700">计划名称 *</span>
                <input
                  type="text"
                  maxLength={60}
                  value={draft.name}
                  onChange={e => setDraft(prev => ({ ...prev, name: e.target.value }))}
                  placeholder="例如：月初上月整月问题单与支付绑定备份"
                  className="w-full rounded-lg border border-slate-300 px-3 py-2 focus:border-sky-500 focus:outline-none"
                />
              </label>

              <label className="space-y-1 sm:col-span-2">
                <span className="font-medium text-slate-700">说明备注</span>
                <input
                  type="text"
                  maxLength={200}
                  value={draft.description}
                  onChange={e => setDraft(prev => ({ ...prev, description: e.target.value }))}
                  placeholder="说明该计划的用途与覆盖范围"
                  className="w-full rounded-lg border border-slate-300 px-3 py-2 focus:border-sky-500 focus:outline-none"
                />
              </label>

              <label className="space-y-1">
                <span className="font-medium text-slate-700">执行频率</span>
                <select
                  value={draft.schedule_type}
                  onChange={e => setDraft(prev => ({ ...prev, schedule_type: e.target.value as any }))}
                  className="w-full rounded-lg border border-slate-300 px-3 py-2 focus:border-sky-500 focus:outline-none"
                >
                  <option value="monthly">每月一次（推荐月初备份）</option>
                  <option value="weekly">每周一次</option>
                  <option value="daily">每天一次</option>
                </select>
              </label>

              {draft.schedule_type === 'monthly' && (
                <label className="space-y-1">
                  <span className="font-medium text-slate-700">每月执行日期（1~28 号）</span>
                  <select
                    value={draft.day_of_month}
                    onChange={e => setDraft(prev => ({ ...prev, day_of_month: Number(e.target.value) }))}
                    className="w-full rounded-lg border border-slate-300 px-3 py-2 focus:border-sky-500 focus:outline-none"
                  >
                    {Array.from({ length: 28 }, (_, i) => i + 1).map(day => (
                      <option key={day} value={day}>每月 {day} 号</option>
                    ))}
                  </select>
                </label>
              )}

              {draft.schedule_type === 'weekly' && (
                <label className="space-y-1">
                  <span className="font-medium text-slate-700">每周执行日</span>
                  <select
                    value={draft.day_of_week}
                    onChange={e => setDraft(prev => ({ ...prev, day_of_week: Number(e.target.value) }))}
                    className="w-full rounded-lg border border-slate-300 px-3 py-2 focus:border-sky-500 focus:outline-none"
                  >
                    {[1, 2, 3, 4, 5, 6, 7].map(d => (
                      <option key={d} value={d}>每{WEEKDAY_LABELS[d]}</option>
                    ))}
                  </select>
                </label>
              )}

              <label className="space-y-1">
                <span className="font-medium text-slate-700">具体执行时间（北京时间）</span>
                <input
                  type="time"
                  value={draft.run_time}
                  onChange={e => setDraft(prev => ({ ...prev, run_time: e.target.value || '02:00' }))}
                  className="w-full rounded-lg border border-slate-300 px-3 py-2 focus:border-sky-500 focus:outline-none"
                />
              </label>

              <label className="space-y-1">
                <span className="font-medium text-slate-700">业务账期口径</span>
                <select
                  value={draft.period_mode}
                  onChange={e => setDraft(prev => ({ ...prev, period_mode: e.target.value as any }))}
                  className="w-full rounded-lg border border-slate-300 px-3 py-2 focus:border-sky-500 focus:outline-none"
                >
                  <option value="previous_month">上月整月（如 12 月 1 号抓 11 月整月）</option>
                  <option value="current_month">当月 1 号至今</option>
                  <option value="yesterday">昨日单日</option>
                </select>
              </label>

              <div className="space-y-1.5 sm:col-span-2">
                <span className="font-medium text-slate-700">城市范围</span>
                <div className="flex items-center gap-4">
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
                  <div className="mt-2 flex flex-wrap gap-1.5 rounded-lg border border-slate-200 bg-slate-50 p-2.5">
                    {availableCities.map(city => {
                      const checked = draft.cities.includes(city);
                      return (
                        <button
                          key={city}
                          type="button"
                          onClick={() =>
                            setDraft(prev => ({
                              ...prev,
                              cities: checked ? prev.cities.filter(c => c !== city) : [...prev.cities, city],
                            }))
                          }
                          className={`rounded-md px-2 py-1 text-[11px] border transition-colors ${
                            checked
                              ? 'border-sky-500 bg-sky-50 text-sky-800 font-medium'
                              : 'border-slate-200 bg-white text-slate-600'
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
                <span className="font-medium text-slate-700">需要定时采集的资料项 *（已选 {draft.datasets.length} 项）</span>
                <div className="space-y-2 rounded-lg border border-slate-200 bg-slate-50/70 p-3">
                  {datasetGroups.map(group => (
                    <div key={group.group} className="space-y-1.5">
                      <div className="text-[11px] font-medium text-slate-500">{group.label}</div>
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
                              className={`rounded-md px-2 py-1 text-[11px] border transition-colors ${
                                checked
                                  ? 'border-sky-500 bg-sky-50 text-sky-800 font-medium'
                                  : 'border-slate-200 bg-white text-slate-600 hover:border-slate-300'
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

              <div className="flex flex-wrap items-center gap-5 sm:col-span-2 pt-1">
                <label className="inline-flex items-center gap-1.5 cursor-pointer text-slate-700">
                  <input
                    type="checkbox"
                    checked={draft.enabled}
                    onChange={e => setDraft(prev => ({ ...prev, enabled: e.target.checked }))}
                  />
                  <span>立即启用此定时计划</span>
                </label>
                <label className="inline-flex items-center gap-1.5 cursor-pointer text-slate-700">
                  <input
                    type="checkbox"
                    checked={draft.catch_up_missed}
                    onChange={e => setDraft(prev => ({ ...prev, catch_up_missed: e.target.checked }))}
                  />
                  <span>关机/重启错过时间后自动补跑当期任务</span>
                </label>
              </div>
            </div>

            <div className="flex justify-end gap-2 border-t border-slate-100 pt-3">
              <button type="button" className="wbx-btn wbx-btn--sm" onClick={() => setModalOpen(false)}>
                取消
              </button>
              <button
                type="button"
                className="wbx-btn wbx-btn--sm wbx-btn--primary"
                disabled={saving}
                onClick={() => void handleSave()}
              >
                {saving && <Loader2 size={12} className="animate-spin" />}
                <span>{draft.id ? '保存修改' : '创建计划'}</span>
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
