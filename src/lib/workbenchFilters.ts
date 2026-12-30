import { extractPayrollReviewAlert, payrollSettlementType, type PayrollQueueTask } from './payrollQueue';

export type PayrollQueueFilterTab = 'all' | 'active' | 'waiting' | 'completed' | 'issue';

export function filterPayrollQueueTasks(
  tasks: PayrollQueueTask[],
  filterTab: PayrollQueueFilterTab,
  keyword: string,
): PayrollQueueTask[] {
  const q = keyword.trim().toLowerCase();
  return tasks.filter(task => {
    if (filterTab === 'active' && !['queued', 'preparing', 'calculating', 'stopping'].includes(task.status)) {
      return false;
    }
    if (filterTab === 'waiting' && !['waiting_confirmation', 'waiting_materials'].includes(task.status)) {
      return false;
    }
    if (filterTab === 'completed' && task.status !== 'completed') {
      return false;
    }
    if (filterTab === 'issue' && !['error', 'cancelled', 'interrupted'].includes(task.status)) {
      return false;
    }
    if (!q) return true;
    const hay = `${task.approval_code || ''} ${task.template_name || ''} ${task.plan?.city || ''} ${task.batch_id || ''} ${task.current_action || ''} ${payrollSettlementType(task)}`.toLowerCase();
    return hay.includes(q);
  });
}

export interface PayrollQueueAdvancedFilter {
  tab: PayrollQueueFilterTab;
  keyword: string;
  city?: string;
  mode?: string;
  missingApprovalOnly?: boolean;
  alertOnly?: boolean;
}

export function filterPayrollQueueAdvanced(
  tasks: PayrollQueueTask[],
  filter: PayrollQueueAdvancedFilter,
): PayrollQueueTask[] {
  const base = filterPayrollQueueTasks(tasks, filter.tab, filter.keyword);
  const city = (filter.city || '').trim();
  const mode = (filter.mode || '').trim();
  return base.filter(task => {
    if (city && (task.plan?.city || '') !== city) return false;
    if (mode && task.mode !== mode && payrollSettlementType(task) !== mode) return false;
    if (filter.missingApprovalOnly && (task.approval_code || '').trim() !== '') return false;
    if (filter.alertOnly && !extractPayrollReviewAlert(task)) return false;
    return true;
  });
}

export interface TaskCenterFilterRecord {
  id: string;
  kind: string;
  status: string;
  created_at: string;
  cities: string[];
  datasets: string[];
  title?: string;
  files: { name: string }[];
}

export function filterTaskCenterRecords<T extends TaskCenterFilterRecord>(
  records: T[],
  params: {
    q?: string;
    status?: string;
    system?: string;
    kind?: string;
    from?: string;
    to?: string;
    archivedIds?: Set<string>;
    archivedOnly?: boolean;
  },
): {
  items: T[];
  counts: { all: number; active: number; attention: number; success: number; stopped: number };
} {
  const archivedIds = params.archivedIds || new Set<string>();
  const q = (params.q || '').trim().toLowerCase();
  const baseVisible = records.filter(r => (params.archivedOnly ? archivedIds.has(r.id) : !archivedIds.has(r.id)));

  // Mutually exclusive buckets: active + attention + success + stopped = all (no overlap for waiting_login/waiting_manual)
  const activeSet = new Set(['queued', 'running', 'cancelling', 'preparing', 'stopping']);
  const attentionSet = new Set(['waiting_login', 'waiting_manual', 'partial', 'error', 'failed', 'interrupted', 'empty', 'needs_review']);
  const stoppedSet = new Set(['cancelled']);

  const counts = {
    all: baseVisible.length,
    active: baseVisible.filter(r => activeSet.has(r.status)).length,
    attention: baseVisible.filter(r => attentionSet.has(r.status)).length,
    success: baseVisible.filter(r => r.status === 'success').length,
    stopped: baseVisible.filter(r => stoppedSet.has(r.status)).length,
  };

  const inferSys = (r: TaskCenterFilterRecord) => {
    if (r.kind === 'payroll') return ['fengshen', 'lanorange_mdr'];
    const out: string[] = [];
    for (const id of r.datasets) {
      if (id === 'baize_employees') out.push('baize');
      else if (id.startsWith('lcmdr_') || id === 'abnormal_riders') out.push('lanorange_mdr');
      else if (['rider_daily', 'xiaoxiang_rider_monthly', 'rider_archive', 'detail_orders', 'detail_kesu', 'detail_reviews', 'rider_order_detail', 'xiaoxiang_attendance_detail', 'xiaoxiang_penalty_detail', 'xiaoxiang_penalty_raw', 'xiaoxiang_activity_site', 'xiaoxiang_activity_person'].includes(id)) out.push('xiaoxiang');
      else out.push('fengshen');
    }
    return out;
  };

  const items = baseVisible.filter(r => {
    if (params.status === 'active' && !activeSet.has(r.status)) return false;
    if (params.status === 'attention' && !attentionSet.has(r.status)) return false;
    if (params.status === 'success' && r.status !== 'success') return false;
    if (params.status === 'stopped' && !stoppedSet.has(r.status)) return false;
    if (params.kind && r.kind !== params.kind) return false;
    if (params.system && !inferSys(r).includes(params.system)) return false;
    const createdDay = (r.created_at || '').slice(0, 10);
    if (params.from && createdDay && createdDay < params.from) return false;
    if (params.to && createdDay && createdDay > params.to) return false;
    if (q) {
      const hay = [
        r.id,
        r.title || '',
        r.cities.join(' '),
        r.datasets.join(' '),
        ...r.files.map(f => f.name),
      ]
        .join(' ')
        .toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  return { items, counts };
}