export type DeductionRow = Record<string, string | number | boolean | null>;
export function validateDeductionRows(value: unknown): DeductionRow[] {
  if (!Array.isArray(value) || !value.length) throw new Error('配置必须包含至少一个站点');
  const keys = new Set<string>();
  for (const row of value) {
    if (!row || typeof row !== 'object' || Array.isArray(row) || !String(row['城市'] || '').trim() || !String(row['团队名称'] || '').trim()) throw new Error('每个站点都需要城市和团队名称');
    const key = JSON.stringify([row['城市'], row['团队名称'], row['团队ID'] || '']);
    if (keys.has(key)) throw new Error('存在重复站点，请核对城市、团队名称和团队 ID');
    keys.add(key);
    for (const value of Object.values(row)) {
      if (value !== null && !['string', 'number', 'boolean'].includes(typeof value)) throw new Error('配置字段必须为文本、数字或开关');
      if (typeof value === 'number' && !Number.isFinite(value)) throw new Error('金额必须为有效数字');
    }
  }
  return value;
}

export function connectionLabel(state?: string) {
  if (state === 'partial') return '部分已验证';
  if (state === 'ready') return '已连接';
  if (state === 'unknown') return '状态未知';
  if (state === 'planned') return '待接入';
  if (['saved'].includes(state || '')) return '待验证';
  if (['starting', 'refreshing', 'sending', 'verifying'].includes(state || '')) return '检查中';
  if (['waiting_login', 'login_required', 'sms_sent', 'manual_required'].includes(state || '')) return '需要验证';
  if (state === 'error') return '连接异常';
  return '未连接';
}

export function connectionSummary(systems: {state?: string; offline?: boolean}[]): string {
  if (!systems.length || systems.some(system => system.offline || system.state === 'unknown' || !system.state)) return '状态未知';
  if (systems.every(system => system.state === 'ready')) return '连接正常';
  if (systems.some(system => system.state === 'error')) return '连接异常';
  if (systems.some(system => ['partial','waiting_login', 'login_required', 'sms_sent', 'manual_required'].includes(system.state || ''))) return '需验证';
  if (systems.some(system => ['starting', 'refreshing'].includes(system.state || ''))) return '连接中';
  return '需连接';
}

import { connectionChips, systemLabel, systemShortLabel } from './platformCatalog';
import {
  getGlobalWorkbenchConfig,
  resolveDatasetCardCopy,
  resolveModuleGroupLabel,
  resolveSubmoduleLabel,
  type GlobalWorkbenchConfig,
} from './workbenchConfig';

// 平台字典已迁移至 `./platformCatalog`（单一数据源），此处仅做兼容再导出，
// 保证既有 `import { SYSTEM_META } from '../lib/workbench'` 无需改动。
export type { SystemKey, SystemMetaItem } from './platformCatalog';
export { SYSTEM_META } from './platformCatalog';


export type BillingPeriodPreset =
  | 'last_full_month'
  | 'current_first_half'
  | 'last_second_half'
  | 'current_month_to_date';

function pad2(n: number): string {
  return String(n).padStart(2, '0');
}

function daysInMonth(year: number, month1Based: number): number {
  return new Date(Date.UTC(year, month1Based, 0)).getUTCDate();
}

export function computeBillingPeriodRange(
  preset: BillingPeriodPreset,
  referenceDateStr: string,
): { start: string; end: string; label: string } {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(referenceDateStr.trim());
  const now = match
    ? { year: Number(match[1]), month: Number(match[2]), day: Number(match[3]) }
    : { year: 2026, month: 1, day: 15 };

  const prevYear = now.month === 1 ? now.year - 1 : now.year;
  const prevMonth = now.month === 1 ? 12 : now.month - 1;
  const prevMonthDays = daysInMonth(prevYear, prevMonth);

  if (preset === 'last_full_month') {
    return {
      start: `${prevYear}-${pad2(prevMonth)}-01`,
      end: `${prevYear}-${pad2(prevMonth)}-${pad2(prevMonthDays)}`,
      label: '上月整月',
    };
  }
  if (preset === 'current_first_half') {
    return {
      start: `${now.year}-${pad2(now.month)}-01`,
      end: `${now.year}-${pad2(now.month)}-15`,
      label: '本月1-15日',
    };
  }
  if (preset === 'last_second_half') {
    return {
      start: `${prevYear}-${pad2(prevMonth)}-16`,
      end: `${prevYear}-${pad2(prevMonth)}-${pad2(prevMonthDays)}`,
      label: '上月16-月末',
    };
  }
  return {
    start: `${now.year}-${pad2(now.month)}-01`,
    end: `${now.year}-${pad2(now.month)}-${pad2(now.day)}`,
    label: '本月至今',
  };
}

export function computeLighthousePeriodRange(
  preset: BillingPeriodPreset,
  referenceDateStr: string,
): { start: string; end: string; label: string; blocked: boolean } {
  const range = computeBillingPeriodRange(preset, referenceDateStr);
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(referenceDateStr.trim());
  if (!match) return { ...range, blocked: false };
  const latest = new Date(Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3])));
  latest.setUTCDate(latest.getUTCDate() - 1);
  const latestStr = latest.toISOString().slice(0, 10);
  if (preset === 'current_first_half' && range.end > latestStr) {
    return { ...range, end: latestStr, blocked: true };
  }
  if (range.end > latestStr) {
    return { ...range, end: latestStr, blocked: range.start > latestStr };
  }
  return { ...range, blocked: false };
}

export function resolveYesterdayDate(referenceDateStr: string): string {
  const trimmed = (referenceDateStr || '').trim();
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(trimmed);
  if (!match) return trimmed;
  const date = new Date(Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3])));
  date.setUTCDate(date.getUTCDate() - 1);
  return date.toISOString().slice(0, 10);
}

export function resolveDefaultSingleMonthRange(referenceDateStr: string): {
  month: string;
  start: string;
  end: string;
} {
  const yesterday = resolveYesterdayDate(referenceDateStr);
  if (/^\d{4}-\d{2}-\d{2}$/.test(yesterday)) {
    const month = yesterday.slice(0, 7);
    return {
      month,
      start: `${month}-01`,
      end: yesterday,
    };
  }
  const fallbackMonth = '2026-01';
  return {
    month: fallbackMonth,
    start: `${fallbackMonth}-01`,
    end: `${fallbackMonth}-31`,
  };
}

export function selectSingleMonth(
  targetMonth: string,
  allowedMonths: string[],
  currentMonths: string[] = [],
): string[] {
  if (allowedMonths.includes(targetMonth)) {
    return [targetMonth];
  }
  const validCurrent = currentMonths.find(m => allowedMonths.includes(m));
  if (validCurrent) return [validCurrent];
  return allowedMonths.length > 0 ? [allowedMonths[0]] : [];
}

export function buildRecentMonths(referenceDateStr: string, count = 12): string[] {
  const match = /^(\d{4})-(\d{2})/.exec(referenceDateStr.trim());
  const year = match ? Number(match[1]) : 2026;
  const month = match ? Number(match[2]) : 1;
  return Array.from({ length: count }, (_, index) => {
    const value = new Date(Date.UTC(year, month - 1 - index, 1));
    return `${value.getUTCFullYear()}-${pad2(value.getUTCMonth() + 1)}`;
  });
}

export function computeMonthSelectionRange(
  monthStr: string,
  referenceDateStr: string,
  options: { capAtYesterday?: boolean } = {},
): { start: string; end: string } {
  const capAtYesterday = options.capAtYesterday !== false;
  const monthMatch = /^(\d{4})-(\d{2})$/.exec(monthStr.trim());
  const refTrimmed = referenceDateStr.trim();
  const refMatch = /^(\d{4})-(\d{2})-(\d{2})$/.exec(refTrimmed);

  const effectiveToday =
    capAtYesterday && refMatch ? resolveYesterdayDate(refTrimmed) : refTrimmed;

  if (!monthMatch) {
    return {
      start: `${effectiveToday.slice(0, 7)}-01`,
      end: effectiveToday,
    };
  }
  const year = Number(monthMatch[1]);
  const month = Number(monthMatch[2]);
  const ym = `${year}-${pad2(month)}`;
  const start = `${ym}-01`;
  if (refMatch && effectiveToday.slice(0, 7) === ym) {
    return { start, end: effectiveToday };
  }
  if (refMatch && ym > effectiveToday.slice(0, 7)) {
    return { start, end: start };
  }
  const lastDay = daysInMonth(year, month);
  return { start, end: `${ym}-${pad2(lastDay)}` };
}

export function toggleMultiMonthSelection(
  currentMonths: string[],
  targetMonth: string,
  allowedMonths: string[],
): string[] {
  if (!allowedMonths.includes(targetMonth)) return currentMonths;
  const validCurrent = [...new Set(currentMonths.filter(m => allowedMonths.includes(m)))].sort();
  if (validCurrent.includes(targetMonth)) {
    if (validCurrent.length <= 1) return validCurrent;
    return validCurrent.filter(m => m !== targetMonth);
  }
  return [...validCurrent, targetMonth].sort();
}

export function areMonthsContiguous(months: string[]): boolean {
  const sorted = [...new Set(months)].sort();
  if (sorted.length <= 1) return true;
  for (let i = 1; i < sorted.length; i += 1) {
    const [prevY, prevM] = sorted[i - 1].split('-').map(Number);
    const [curY, curM] = sorted[i].split('-').map(Number);
    if (!Number.isFinite(prevY) || !Number.isFinite(prevM) || !Number.isFinite(curY) || !Number.isFinite(curM)) {
      return false;
    }
    const prevIdx = prevY * 12 + (prevM - 1);
    const curIdx = curY * 12 + (curM - 1);
    if (curIdx - prevIdx !== 1) return false;
  }
  return true;
}

export interface MonthRunChunk {
  months: string[];
  start: string;
  end: string;
}

export function buildMultiMonthRunRanges(
  selectedMonths: string[],
  referenceDateStr: string,
  options: {
    capAtYesterday?: boolean;
    minDate?: string;
    maxDate?: string;
    maxDaysPerRun?: number;
  } = {},
): MonthRunChunk[] {
  const { capAtYesterday = true, minDate, maxDate, maxDaysPerRun } = options;
  const sorted = [...new Set(selectedMonths.filter(m => /^\d{4}-\d{2}$/.test(m)))].sort();
  const perMonth: MonthRunChunk[] = [];
  for (const month of sorted) {
    const base = computeMonthSelectionRange(month, referenceDateStr, { capAtYesterday });
    const clampedStart = minDate && base.start < minDate ? minDate : base.start;
    const clampedEnd = maxDate && base.end > maxDate ? maxDate : base.end;
    if (clampedStart <= clampedEnd) {
      perMonth.push({ months: [month], start: clampedStart, end: clampedEnd });
    }
  }
  if (perMonth.length <= 1) return perMonth;

  const merged: MonthRunChunk[] = [perMonth[0]];
  for (let i = 1; i < perMonth.length; i += 1) {
    const prev = merged[merged.length - 1];
    const curr = perMonth[i];
    const isContiguous = areMonthsContiguous([prev.months[prev.months.length - 1], curr.months[0]]);
    const combinedDays = computeDateRangeSpanDays(prev.start, curr.end);
    const withinLimit = !maxDaysPerRun || (combinedDays !== null && combinedDays <= maxDaysPerRun);
    if (isContiguous && withinLimit) {
      merged[merged.length - 1] = {
        months: [...prev.months, ...curr.months],
        start: prev.start,
        end: curr.end,
      };
    } else {
      merged.push(curr);
    }
  }
  return merged;
}

export interface BuiltinScenarioPreset {
  id: string;
  name: string;
  systemTag: '风神' | '新蓝橙';
  description: string;
  datasets: string[];
}

export const BUILTIN_DOWNLOAD_SCENARIOS: BuiltinScenarioPreset[] = [
  {
    id: 'shangou_monthly_payroll',
    name: '闪购月度核算包',
    systemTag: '风神',
    description: '配送费 + 违规扣款 + 月度UB账单 + 骑手风神绑定 + 骑手信息',
    datasets: ['delivery_fee', 'penalty', 'rider_monthly', 'receive_account', 'rider_info'],
  },
  {
    id: 'shangou_daily_monitor',
    name: '闪购日常监控包',
    systemTag: '风神',
    description: '骑手数据明细 + 欺诈单',
    datasets: ['rider_detail', 'fraud'],
  },
  {
    id: 'lanorange_mdr_hr_full',
    name: '新蓝橙人事全量包',
    systemTag: '新蓝橙',
    description: '骑手档案 + 兼职价格档案 + 离职/批量离职 + 请假全量表',
    datasets: [
      'lcmdr_archive',
      'lcmdr_part_price',
      'lcmdr_exit',
      'lcmdr_batch_exit',
      'lcmdr_leave',
    ],
  },
];

export function inferDatasetSystemTag(datasetId: string, mode?: string): '风神' | '新蓝橙' | '商翼' | '小象灯塔' | '灯塔' {
  if (mode === 'xiaoxiang') return '灯塔';
  const normalized = (datasetId || '').toLowerCase();
  if (normalized === 'rider_daily' || normalized === 'xiaoxiang_rider_monthly' || normalized === 'rider_archive' || normalized === 'detail_orders' || normalized === 'detail_kesu' || normalized === 'detail_reviews' || normalized === 'rider_order_detail' || normalized === 'xiaoxiang_attendance_detail' || normalized === 'xiaoxiang_penalty_detail' || normalized === 'xiaoxiang_penalty_raw' || normalized === 'xiaoxiang_activity_site' || normalized === 'xiaoxiang_activity_person') return '灯塔';
  if (normalized.includes('shangyi') || normalized.includes('baize')) return '商翼';
  if (normalized.startsWith('lcmdr_') || normalized === 'abnormal_riders' || normalized === 'part_price' || normalized === 'rider_profile') {
    return '新蓝橙';
  }
  return '风神';
}

export interface GenerationReportCardMeta {
  id: 'payment_binding' | 'abnormal_followup' | 'deduction_rebind' | 'xiaoxiang_abnormal_followup' | 'abnormal_riders' | 'problem';
  title: string;
  systems: ('风神' | '新蓝橙' | '小象灯塔' | '商翼')[];
  granularity: string;
  summary: string;
  requiresCityAndDate: boolean;
}

export const GENERATION_REPORT_CARDS: GenerationReportCardMeta[] = [
  {
    id: 'payment_binding',
    title: '支付绑定',
    systems: ['风神', '新蓝橙'],
    granularity: '按城市 · 按月拆分',
    summary: '自动关联风神收薪绑定与新蓝橙、发薪人事档案，输出周期内有单支付绑定表及多城汇总。',
    requiresCityAndDate: true,
  },
  {
    id: 'abnormal_followup',
    title: '异常跟进',
    systems: ['风神', '新蓝橙'],
    granularity: '按城市 · 按月拆分',
    summary: '以支付绑定为基准，关联物资租用、月度UB账单、新蓝橙价格与骑手档案，定位异常待跟进名单。',
    requiresCityAndDate: true,
  },
  {
    id: 'deduction_rebind',
    title: '扣款方案换绑情况',
    systems: ['风神'],
    granularity: '按城市 · 按月拆分',
    summary: '以 UB 薪资方案绑定（生效中 >= 202612）为主口径并对照风神月度 UB 账单，输出城市/站点汇总（含绑定状态）、明细及三份原始底表。',
    requiresCityAndDate: true,
  },
  {
    id: 'xiaoxiang_abnormal_followup',
    title: '小象异常跟进',
    systems: ['小象灯塔', '新蓝橙', '商翼'],
    granularity: '小象全城 · 按月拆分',
    summary: '联合采集小象灯塔骑手档案、日维度分析与蓝橙、商翼资料，按城市输出异常跟进明细与汇总表。',
    requiresCityAndDate: false,
  },
  {
    id: 'abnormal_riders',
    title: '异常名单',
    systems: ['新蓝橙'],
    granularity: '全部城市 · 全量交付',
    summary: '自动汇总新蓝橙 5 类离职、请假与骑手档案，无需风神登录即可生成全城异常名单工作簿。',
    requiresCityAndDate: false,
  },
  {
    id: 'problem',
    title: '问题单',
    systems: ['风神'],
    granularity: '按城市 · 按日期范围',
    summary: '按城市与日期范围采集风神问题单并过滤取分离站点，生成问题单汇总与明细工作簿。',
    requiresCityAndDate: true,
  },
];

export interface PayrollModeCardMeta {
  id: 'fengshen' | 'manual' | 'xiaoxiang';
  title: string;
  systems: ('风神' | '新蓝橙' | '灯塔')[];
  subtitle: string;
  badge?: string;
}

export const PAYROLL_MODE_CARDS: PayrollModeCardMeta[] = [
  {
    id: 'fengshen',
    title: '淘宝闪购 · 自动齐套',
    systems: ['风神', '新蓝橙'],
    subtitle: '上传薪资申请表后，自动拉取风神账单与新蓝橙人事价格档案',
    badge: '推荐',
  },
  {
    id: 'manual',
    title: '淘宝闪购 · 手动上传',
    systems: ['风神', '新蓝橙'],
    subtitle: '随薪资申请表一并上传或逐项补传风神与新蓝橙原始资料',
  },
  {
    id: 'xiaoxiang',
    title: '美团灯塔 · 手动上传',
    systems: ['灯塔'],
    subtitle: '上传灯塔薪资申请表与日期配送单',
    badge: '独立引擎',
  },
];

export function extractDeductionColumns(rows: DeductionRow[]): {
  metaColumns: string[];
  deductionColumns: string[];
} {
  const metaColumns = ['城市', '团队名称', '团队ID'];
  const metaSet = new Set(metaColumns);
  const seen = new Set<string>();
  const deductionColumns: string[] = [];
  for (const row of rows) {
    for (const key of Object.keys(row)) {
      if (metaSet.has(key) || seen.has(key) || key.endsWith('_isKw') || key === '说明') continue;
      seen.add(key);
      deductionColumns.push(key);
    }
  }
  return { metaColumns, deductionColumns };
}

export function classifyTemplateCategory(filename: string): {
  tag: '淘宝闪购' | '美团小象' | '通用模板';
  badgeClass: string;
} {
  const lower = (filename || '').toLowerCase();
  if (lower.includes('小象') || lower.includes('灯塔') || lower.includes('美团') || lower.includes('xiaoxiang')) {
    return { tag: '美团小象', badgeClass: 'is-dengta' };
  }
  if (lower.includes('闪购') || lower.includes('风神') || lower.includes('template') || lower.includes('兼职')) {
    return { tag: '淘宝闪购', badgeClass: 'is-fengshen' };
  }
  return { tag: '通用模板', badgeClass: 'is-lanorange' };
}

export function getWorkbenchBreadcrumb(
  workspaceView: 'create' | 'history' | 'pickup',
  taskKind: 'download' | 'generate' | 'payroll',
): { section: string; title: string; subtitle: string } {
  if (workspaceView === 'pickup') return {section:'任务与归档',title:'文件领取',subtitle:'领取已完成任务的成品文件，或浏览局域网共享电脑文件'};
  if (workspaceView === 'history') {
    return {
      section: '任务与归档',
      title: '任务与产出中心',
      subtitle: '统一查看任务、下载结果和整理历史记录',
    };
  }
  if (taskKind === 'generate') {
    return {
      section: '新建业务',
      title: '业务报表生成',
      subtitle: '选择目标业务报表，系统自动关联风神与新蓝橙底层资料生成成品表',
    };
  }
  if (taskKind === 'payroll') {
    return {
      section: '新建业务',
      title: '兼职薪资结算',
      subtitle: '上传申请表，自动识别范围并准备资料、核算，完成后下载结果',
    };
  }
  return {
    section: '新建业务',
    title: '资料下载采集',
    subtitle: '风神按城市与账期采集，新蓝橙按授权城市导出，白泽商翼全量直采；灯塔手动上传',
  };
}

export function getPayrollSidebarBadge(
  status?: string,
  isRunning?: boolean,
): { label: string; tone: 'active' | 'warn' | 'ready' | 'done' } | null {
  if (isRunning || status === 'calculating' || status === 'preparing') {
    return { label: '核算中', tone: 'active' };
  }
  if (status === 'pending_download' || status === 'waiting_materials') {
    return { label: '待补齐', tone: 'warn' };
  }
  if (status === 'ready') {
    return { label: '待核算', tone: 'ready' };
  }
  if (status === 'calculated') {
    return { label: '已出表', tone: 'done' };
  }
  return null;
}

export interface SidebarNavItemSpec {
  id: string;
  label: string;
  subLabel?: string;
  iconKey:
    | 'compass'
    | 'layers'
    | 'users-round'
    | 'radar'
    | 'building-2'
    | 'bar-chart-3'
    | 'wallet-cards'
    | 'badge-dollar-sign'
    | 'folder-check'
    | 'sliders-horizontal'
    | 'file-spreadsheet'
    | 'calendar-clock';
}

export interface SidebarNavGroupSpec {
  id: 'collection' | 'business';
  title: '数据采集' | '核算与业务';
  items: SidebarNavItemSpec[];
}

export const PRIMARY_NAV_ITEMS: SidebarNavItemSpec[] = [
  { id: 'collection', label: '数据采集', iconKey: 'compass' },
  { id: 'payroll', label: '薪资核算', iconKey: 'wallet-cards' },
];

export type CollectionSubView = 'create' | 'history';
export type PayrollSubView = 'batches' | 'fulltime' | 'deductions' | 'templates' | 'overdue' | 'price-archive';

export const COLLECTION_SUB_VIEWS: { id: CollectionSubView; label: string; iconKey: SidebarNavItemSpec['iconKey'] }[] = [
  { id: 'create', label: '新建采集', iconKey: 'compass' },
  { id: 'history', label: '任务中心', iconKey: 'folder-check' },
];

export const PAYROLL_SUB_VIEWS: { id: PayrollSubView; label: string; iconKey: SidebarNavItemSpec['iconKey'] }[] = [
  { id: 'batches', label: '兼职核算', iconKey: 'wallet-cards' },
  { id: 'fulltime', label: '全职核算', iconKey: 'wallet-cards' },
  { id: 'deductions', label: '扣款配置', iconKey: 'sliders-horizontal' },
  { id: 'templates', label: '模板中心', iconKey: 'file-spreadsheet' },
  { id: 'overdue', label: '超期提审', iconKey: 'calendar-clock' },
  { id: 'price-archive', label: '价格档案', iconKey: 'file-spreadsheet' },
];

export const SIDEBAR_NAV_GROUPS: SidebarNavGroupSpec[] = [
  {
    id: 'collection',
    title: '数据采集',
    items: [
      { id: 'fengshen', label: '风神数据', iconKey: 'compass' },
      { id: 'lanorange_mdr', label: '蓝橙', subLabel: '蓝橙数据', iconKey: 'building-2' },
      { id: 'xiaoxiang', label: '小象灯塔', iconKey: 'radar' },
    ],
  },
  {
    id: 'business',
    title: '核算与业务',
    items: [
      { id: 'payroll', label: '兼职核算', iconKey: 'wallet-cards' },
      { id: 'deductions', label: '扣款配置', iconKey: 'sliders-horizontal' },
      { id: 'templates', label: '模板中心', iconKey: 'file-spreadsheet' },
    ],
  },
];

export const SIDEBAR_FOOTER_ITEM: SidebarNavItemSpec = {
  id: 'history',
  label: '任务中心',
  iconKey: 'folder-check',
};

export interface HeaderModuleContext {
  groupLabel: string;
  title: string;
  subtitle: string;
  description?: string;
  iconKey: SidebarNavItemSpec['iconKey'];
}

export function getPrimaryHeaderContext(options: {
  workspaceView: 'create' | 'history' | 'pickup';
  taskKind: 'download' | 'generate' | 'payroll';
  downloadPlatform: 'fengshen' | 'lanorange_mdr' | 'payout' | 'xiaoxiang';
  payrollSubView?: PayrollSubView;
}): HeaderModuleContext {
  const { workspaceView, taskKind, downloadPlatform, payrollSubView = 'batches' } = options;

  if (workspaceView === 'pickup') {
    return {
      groupLabel: '任务记录',
      title: '文件领取',
      subtitle: '按任务领取本机成品，或浏览局域网共享电脑的成品文件',
      iconKey: 'folder-check',
    };
  }

  if (workspaceView === 'create' && taskKind === 'payroll') {
    if (payrollSubView === 'deductions') {
      return {
        groupLabel: '薪资核算',
        title: '扣款配置',
        subtitle: '按城市与团队维护站点默认扣款金额、关键词匹配规则及批量同步',
        iconKey: 'sliders-horizontal',
      };
    }
    if (payrollSubView === 'templates') {
      return {
        groupLabel: '薪资核算',
        title: '标准模板中心',
        subtitle: '下载与更新淘宝闪购、美团小象等兼职薪资核算标准 Excel 模板',
        iconKey: 'file-spreadsheet',
      };
    }
    if (payrollSubView === 'overdue') {
      return {
        groupLabel: '薪资核算',
        title: '超期提审',
        subtitle: '查看新蓝橙超期提审骑手每日单价，一键横向转纵向导出便于公式匹配',
        iconKey: 'calendar-clock',
      };
    }
    if (payrollSubView === 'price-archive') {
      return {
        groupLabel: '薪资核算',
        title: '价格档案',
        subtitle: '查询新蓝橙兼职骑手每日单价，支持按月份筛选与全量 Excel 导出',
        iconKey: 'file-spreadsheet',
      };
    }
    return {
      groupLabel: '薪资核算',
      title: '兼职核算',
      subtitle: '上传薪资申请表，自动识别范围、齐套资料并执行兼职核算',
      iconKey: 'wallet-cards',
    };
  }

  if (workspaceView === 'history') {
    return {
      groupLabel: '数据采集',
      title: '任务中心',
      subtitle: '统一查看跨平台采集任务、业务报表与核算进度，一键领取产出文件',
      iconKey: 'folder-check',
    };
  }

  if (workspaceView === 'create' && taskKind === 'generate') {
    return {
      groupLabel: '业务报表',
      title: '业务报表',
      subtitle: '支付绑定、异常跟进、异常名单、问题单独立生成工作台',
      iconKey: 'bar-chart-3',
    };
  }

  const platformNames: Record<'fengshen' | 'lanorange_mdr' | 'payout' | 'xiaoxiang', string> = {
    fengshen: '风神数据',
    lanorange_mdr: '蓝橙数据',
    payout: '发薪平台（白泽商翼）',
    xiaoxiang: systemLabel('xiaoxiang'),
  };

  return {
    groupLabel: '数据采集',
    title: platformNames[downloadPlatform] || '跨平台数据采集',
    subtitle: '四合一跨平台数据采集工作台 · 切换平台保留已选资料，支持一键合并提交多平台任务',
    iconKey: 'compass',
  };
}

export function getHeaderModuleContext(
  workspaceView: 'create' | 'history' | 'pickup',
  taskKind: 'download' | 'generate' | 'payroll',
  downloadPlatform: 'fengshen' | 'lanorange_mdr' | 'payout' | 'xiaoxiang',
  historyAll: boolean,
  cfg: GlobalWorkbenchConfig = getGlobalWorkbenchConfig(),
): HeaderModuleContext {
  const collectionGroupLabel = resolveModuleGroupLabel('collection', cfg);
  const reportsGroupLabel = resolveModuleGroupLabel('reports', cfg);
  const payrollGroupLabel = resolveModuleGroupLabel('payroll', cfg);
  if (workspaceView === 'pickup') {
    return {
      groupLabel: '任务记录',
      title: resolveSubmoduleLabel('workspace:pickup', '文件领取', cfg),
      subtitle: '按任务领取本机成品，或浏览局域网共享电脑的成品文件',
      iconKey: 'folder-check',
    };
  }
  if (workspaceView === 'history' && historyAll) {
    return {
      groupLabel: '任务记录',
      title: '任务中心',
      subtitle: '统一查看任务、下载结果和整理历史记录',
      iconKey: 'folder-check',
    };
  }
  if (taskKind === 'generate') {
    return {
      groupLabel: reportsGroupLabel,
      title: reportsGroupLabel,
      subtitle: '支付绑定、异常跟进、异常名单、问题单自动关联生成',
      iconKey: 'bar-chart-3',
    };
  }
  if (taskKind === 'payroll') {
    return {
      groupLabel: '核算与业务',
      title: payrollGroupLabel,
      subtitle: '上传薪资申请表，自动识别范围、齐套资料并执行兼职核算',
      iconKey: 'wallet-cards',
    };
  }
  if (downloadPlatform === 'lanorange_mdr') {
    return {
      groupLabel: collectionGroupLabel,
      title: resolveSubmoduleLabel('platform:lanorange_mdr', '蓝橙数据', cfg),
      subtitle: '新蓝橙骑手档案、离职请假、兼全职变更、佣金代领与兼职价格档案采集',
      iconKey: 'building-2',
    };
  }
  if (downloadPlatform === 'payout') {
    return {
      groupLabel: collectionGroupLabel,
      title: resolveSubmoduleLabel('platform:payout', '发薪平台', cfg),
      subtitle: '白泽商翼全量员工档案采集、授权巡检与结果领取',
      iconKey: 'users-round',
    };
  }
  if (downloadPlatform === 'xiaoxiang') {
    return {
      groupLabel: collectionGroupLabel,
      title: resolveSubmoduleLabel('platform:xiaoxiang', '小象灯塔', cfg),
      subtitle: '灯塔商配送日维度骑手分析、骑手档案与订单明细采集',
      iconKey: 'radar',
    };
  }
  return {
    groupLabel: collectionGroupLabel,
    title: resolveSubmoduleLabel('platform:fengshen', '风神数据', cfg),
    subtitle: '按城市与账期采集配送费、违规扣款、UB账单与考勤源表',
    iconKey: 'compass',
  };
}

export interface StageHeaderMeta {
  title: string;
  createTabLabel: '新建下载' | '生成报表';
  historyTabLabel: '本模块记录';
  subtitle: string;
}

export function getStageHeaderMeta(
  taskKind: 'download' | 'generate',
  platform?: 'fengshen' | 'lanorange_mdr' | 'payout' | 'xiaoxiang',
  view: 'create' | 'history' = 'create',
  cfg: GlobalWorkbenchConfig = getGlobalWorkbenchConfig(),
): StageHeaderMeta {
  if (taskKind === 'generate') {
    return {
      title: resolveModuleGroupLabel('reports', cfg),
      createTabLabel: '生成报表',
      historyTabLabel: '本模块记录',
      subtitle:
        view === 'history'
          ? '查看本模块已生成的业务报表进度并领取产出文件。'
          : '选择目标表，系统自动关联来源资料。',
    };
  }
  const titleMap: Record<'fengshen' | 'lanorange_mdr' | 'payout' | 'xiaoxiang', string> = {
    fengshen: '风神下载',
    lanorange_mdr: '新蓝橙下载',
    payout: '发薪平台',
    xiaoxiang: '灯塔下载',
  };
  const customPlatformName = platform ? cfg.module_names.items[`platform:${platform}`]?.trim() : '';
  const title = customPlatformName || (platform ? titleMap[platform] : '资料下载');
  return {
    title,
    createTabLabel: '新建下载',
    historyTabLabel: '本模块记录',
    subtitle:
      view === 'history'
        ? '查看本模块采集任务进度、核对分项状态并领取产出文件。'
        : platform === 'payout'
          ? '勾选需要导出的发薪数据源，全站全城实时直采并自动归档。'
          : '选择所需资料，再确认处理范围。',
  };
}


export type PlatformDotTone = 'ready' | 'warn' | 'busy' | 'idle';

export type PlatformStatusMap = Record<string, { state?: string; busy?: boolean; offline?: boolean } | undefined>;

export interface PlatformStatusChip {
  key: 'fengshen' | 'lanorange' | 'lanorange_mdr' | 'baize' | 'xiaoxiang';
  shortLabel: '风神' | '蓝橙' | '新蓝橙' | '商翼' | '灯塔';
  tone: PlatformDotTone;
  statusText: string;
}

export function getPlatformStatusCluster(
  states: Record<string, { state?: string; busy?: boolean; offline?: boolean } | undefined>,
  fengshenFallback?: { state?: string; busy?: boolean; offline?: boolean } | null,
): PlatformStatusChip[] {
  const defs: { key: PlatformStatusChip['key']; shortLabel: PlatformStatusChip['shortLabel'] }[] =
    connectionChips().map(item => ({ key: item.key, shortLabel: item.shortName }));
  return defs.map(({ key, shortLabel }) => {
    const raw = states[key] || (key === 'fengshen' ? fengshenFallback || {} : {});
    const state = raw?.state || '';
    if (raw?.offline) {
      return { key, shortLabel, tone: 'idle', statusText: '状态未知' };
    }
    if (state === 'ready') {
      return { key, shortLabel, tone: 'ready', statusText: '已连接' };
    }
    if (raw?.busy || ['starting', 'refreshing', 'sending', 'verifying'].includes(state)) {
      return { key, shortLabel, tone: 'busy', statusText: '连接中' };
    }
    if (['waiting_login', 'login_required', 'sms_sent', 'manual_required', 'partial', 'error'].includes(state)) {
      return { key, shortLabel, tone: 'warn', statusText: connectionLabel(state) };
    }
    return { key, shortLabel, tone: 'idle', statusText: connectionLabel(state) };
  });
}

export function getPlatformCardBadge(
  value: { state?: string; offline?: boolean; busy?: boolean; cancelling?: boolean; release_state?: string },
  pendingAction?: string,
): { label: string; tone: PlatformDotTone } {
  if (pendingAction === 'logout') return { label: '退出中', tone: 'busy' };
  if (pendingAction === 'verify') return { label: '验证中', tone: 'busy' };
  if (value.offline) return { label: '连接不可用', tone: 'idle' };
  if (value.cancelling) return { label: '退出中', tone: 'busy' };
  if (value.state === 'ready') return { label: '已连接', tone: 'ready' };
  if (
    ['releasing', 'timeout', 'terminated', 'unconfirmed', 'starting', 'checking', 'refreshing', 'sending', 'verifying'].includes(
      value.release_state || value.state || '',
    )
  ) {
    return { label: '连接中', tone: 'busy' };
  }
  if (
    ['waiting_login', 'sms_sent', 'manual_required', 'saved'].includes(value.state || '') ||
    (value.state === 'login_required' && value.busy)
  ) {
    return { label: '需验证', tone: 'warn' };
  }
  if (value.state === 'partial') return { label: '部分可用', tone: 'warn' };
  if (value.state === 'unknown') return { label: '状态待确认', tone: 'idle' };
  return { label: '未登录', tone: 'idle' };
}


export interface NotificationTaskFile {
  id: string;
  name: string;
  city: string;
  bytes: number;
  url?: string;
}

export interface NotificationTaskItem {
  id: string;
  title: string;
  scopeText: string;
  periodText?: string;
  systemTag: '风神' | '新蓝橙' | '商翼' | '小象灯塔' | '灯塔';
  kind: 'download' | 'generate' | 'payroll';
  status: 'running' | 'blocked' | 'completed' | 'failed';
  progress?: number;
  phaseText?: string;
  availableFiles: number;
  claimed?: boolean;
  createdAt?: string;
  batchId?: string;
  outputPath?: string;
  actionRunId?: string;
  platformKey?: 'fengshen' | 'lanorange_mdr' | 'baize' | 'xiaoxiang';
  files?: NotificationTaskFile[];
}

export interface DownloadCapsuleState {
  mode: 'running' | 'blocked' | 'completed' | 'idle';
  tone: 'active' | 'warn' | 'ready' | 'idle';
  label: string;
  progress?: number;
  runningCount: number;
  blockedCount: number;
  unclaimedCount: number;
  unclaimedFileCount: number;
  failedCount?: number;
  totalCount: number;
}

export function computeDownloadCapsuleState(tasks: NotificationTaskItem[]): DownloadCapsuleState {
  const runningTasks = tasks.filter(item => item.status === 'running');
  const blockedTasks = tasks.filter(item => item.status === 'blocked');
  const failedTasks = tasks.filter(item => item.status === 'failed');
  const unclaimedTasks = tasks.filter(
    item => item.status === 'completed' && item.availableFiles > 0 && !item.claimed,
  );
  const unclaimedFileCount = unclaimedTasks.reduce((sum, item) => sum + item.availableFiles, 0);

  if (blockedTasks.length > 0) {
    return {
      mode: 'blocked',
      tone: 'warn',
      label: `${blockedTasks.length} 项任务等待登录验证`,
      runningCount: runningTasks.length,
      blockedCount: blockedTasks.length,
      unclaimedCount: unclaimedTasks.length,
      unclaimedFileCount,
      failedCount: failedTasks.length,
      totalCount: tasks.length,
    };
  }

  if (runningTasks.length > 0) {
    const first = runningTasks[0];
    const avgProgress = Math.max(
      1,
      Math.min(
        99,
        Math.round(
          runningTasks.reduce((sum, item) => sum + (item.progress ?? 50), 0) / runningTasks.length,
        ),
      ),
    );
    const label =
      runningTasks.length === 1
        ? `${first.title} (${Math.round(first.progress ?? avgProgress)}%)`
        : `${runningTasks.length} 项任务进行中 (${avgProgress}%)`;
    return {
      mode: 'running',
      tone: 'active',
      label,
      progress: avgProgress,
      runningCount: runningTasks.length,
      blockedCount: 0,
      unclaimedCount: unclaimedTasks.length,
      unclaimedFileCount,
      failedCount: failedTasks.length,
      totalCount: tasks.length,
    };
  }

  if (unclaimedTasks.length > 0) {
    return {
      mode: 'completed',
      tone: 'ready',
      label: `下载已完成 · ${unclaimedFileCount} 份文件待领取`,
      runningCount: 0,
      blockedCount: 0,
      unclaimedCount: unclaimedTasks.length,
      unclaimedFileCount,
      failedCount: failedTasks.length,
      totalCount: tasks.length,
    };
  }

  return {
    mode: 'idle',
    tone: 'idle',
    label: tasks.length > 0 ? `下载通知 · ${tasks.length}` : '下载通知',
    runningCount: 0,
    blockedCount: 0,
    unclaimedCount: 0,
    unclaimedFileCount: 0,
    failedCount: failedTasks.length,
    totalCount: tasks.length,
  };
}

export type NotificationFilterTab = 'all' | 'downloading' | 'completed' | 'failed';

export function filterNotificationTasks(
  tasks: NotificationTaskItem[],
  filter: NotificationFilterTab,
): NotificationTaskItem[] {
  if (filter === 'downloading') {
    return tasks.filter(item => item.status === 'running' || item.status === 'blocked');
  }
  if (filter === 'completed') {
    return tasks.filter(item => item.status === 'completed');
  }
  if (filter === 'failed') {
    return tasks.filter(item => item.status === 'failed');
  }
  return tasks;
}

export function toggleNotificationFilterTab(
  current: NotificationFilterTab,
  clicked: 'downloading' | 'completed' | 'failed',
): NotificationFilterTab {
  return current === clicked ? 'all' : clicked;
}


export type DatasetCardTone = 'city' | 'monthly' | 'snapshot' | 'merchant' | 'full' | 'lighthouse';

export interface DatasetCardMeta {
  id: string;
  title: string;
  scopeTag: string;
  tone: DatasetCardTone;
  desc: string;
}

const DATASET_CARD_META_MAP: Record<string, Omit<DatasetCardMeta, 'id'>> = {
  // 风神数据
  invitation_records: {
    title: '线上拉新',
    scopeTag: '城市·按月/全量',
    tone: 'city',
    desc: '含邀请记录（30列含老新身份证与蓝橙档案）、拉新考核进度（25列逐期诊断）、风神线上拉线（UB 1:1核销）及骑手详情明细',
  },
  offline_referrals: {
    title: '线下内推',
    scopeTag: '城市·按月/全量',
    tone: 'city',
    desc: '蓝橙档案淘闪全职线下内推明细（12列），支持导出全部月份（默认）或按入职月份筛选',
  },
  rider_activity_detail: {
    title: '骑士活动明细',
    scopeTag: '城市·按月/全量',
    tone: 'city',
    desc: '平台短线活动明细（18列）与长线活动明细（20列），同步发放月份（无采集记录表）',
  },
  attendance_detail: {
    title: '骑手出勤',
    scopeTag: '城市·账期',
    tone: 'city',
    desc: '支持多选城市，按近90天内的日期下载各城市出勤明细',
  },
  delivery_fee: {
    title: '配送费',
    scopeTag: '城市·账期',
    tone: 'city',
    desc: '站点完单量、基础费与补贴',
  },
  penalty: {
    title: '违规扣款',
    scopeTag: '城市·账期',
    tone: 'city',
    desc: '投诉、超时与差评扣款明细',
  },
  rider_monthly: {
    title: '风神账单',
    scopeTag: '城市·按月',
    tone: 'monthly',
    desc: '自然月骑手 UB 综合核算账单',
  },
  fraud: {
    title: '欺诈单',
    scopeTag: '城市·账期',
    tone: 'city',
    desc: '虚假妥投、刷单与风控明细',
  },
  problem: {
    title: '问题单',
    scopeTag: '城市·账期',
    tone: 'city',
    desc: '配送异常、餐损与判责明细',
  },
  receive_account: {
    title: '风神绑定',
    scopeTag: '城市·按月',
    tone: 'monthly',
    desc: '收薪账户与风神身份绑定明细',
  },
  rider_detail: {
    title: '骑手详情',
    scopeTag: '城市·账期',
    tone: 'city',
    desc: '日均单量、在线时长与准时率',
  },
  rider_info: {
    title: '骑手信息导出',
    scopeTag: '城市·快照',
    tone: 'snapshot',
    desc: '在网骑手身份、站点与入职表',
  },
  goods_rent: {
    title: '物资租用登记',
    scopeTag: '城市·快照',
    tone: 'snapshot',
    desc: '工服、餐箱及电池领用扣款表',
  },
  salary_plan_binding: {
    title: '薪资方案绑定',
    scopeTag: '城市·快照',
    tone: 'snapshot',
    desc: '直采 UB 薪资配置台薪资方案绑定（生效中/待生效/待确认），含扣款方案、生效时间与生效状态',
  },
  payment_binding: {
    title: '支付绑定',
    scopeTag: '生成·按月',
    tone: 'monthly',
    desc: '自动关联风神收薪绑定与新蓝橙、发薪档案，输出支付绑定及多城汇总',
  },
  abnormal_followup: {
    title: '异常跟进',
    scopeTag: '生成·按月',
    tone: 'monthly',
    desc: '以支付绑定为基准，关联物资、UB账单与新蓝橙价格档案，输出异常待跟进表',
  },
  deduction_rebind: {
    title: '扣款方案换绑情况',
    scopeTag: '生成·按月',
    tone: 'monthly',
    desc: '以 UB 薪资方案绑定（生效中>=202612）为主口径并对照风神 UB 账单，输出城市/站点汇总（含绑定状态）、明细与原始底表',
  },
  xiaoxiang_abnormal_followup: {
    title: '小象异常跟进',
    scopeTag: '生成·按月',
    tone: 'monthly',
    desc: '联合采集小象灯塔、新蓝橙与商翼 5 项资料，按城市输出小象异常骑手跟进表及汇总',
  },
  abnormal_riders: {
    title: '异常名单',
    scopeTag: '生成·全量',
    tone: 'full',
    desc: '固定全城全量汇总新蓝橙离职、请假与骑手档案（免选城市与月份）',
  },
  delivery_waybill: {
    title: '运单数据',
    scopeTag: '城市·账期',
    tone: 'city',
    desc: '按运单终态时间导出城市运单明细，支持全城送标品筛选',
  },
  // 新蓝橙数据
  lcmdr_archive: {
    title: '骑手档案',
    scopeTag: '城市·全量',
    tone: 'full',
    desc: '新蓝橙系统骑手在职与离职人事档案明细',
  },
  lcmdr_exit: {
    title: '骑手离职',
    scopeTag: '城市·全量',
    tone: 'full',
    desc: '新蓝橙系统骑手离职审批与结算明细',
  },
  lcmdr_batch_exit: {
    title: '批量离职',
    scopeTag: '城市·全量',
    tone: 'full',
    desc: '新蓝橙系统批量离职处理归档明细',
  },
  lcmdr_exit_report: {
    title: '离职报备',
    scopeTag: '城市·全量',
    tone: 'full',
    desc: '新蓝橙系统站点上报离职报备记录',
  },
  lcmdr_leave: {
    title: '骑手请假',
    scopeTag: '城市·全量',
    tone: 'full',
    desc: '新蓝橙系统骑手请假与休假审批明细',
  },
  lcmdr_type_change: {
    title: '骑手兼全职变更',
    scopeTag: '城市·全量',
    tone: 'full',
    desc: '新蓝橙系统兼职与全职身份转换记录',
  },
  lcmdr_commission_proxy: {
    title: '佣金代领',
    scopeTag: '城市·按月',
    tone: 'monthly',
    desc: '新蓝橙系统按月佣金代发代领明细表',
  },
  lcmdr_part_price: {
    title: '兼职价格档案',
    scopeTag: '城市·按月',
    tone: 'monthly',
    desc: '新蓝橙系统各城市站点兼职阶梯单价表',
  },
  // 天津商翼（已归入风神数据选择资料）
  baize_employees: {
    title: '天津商翼',
    scopeTag: '全站·全量',
    tone: 'snapshot',
    desc: '直采白泽商翼全量在职与离职员工原始档案表，无需选城市与账期',
  },
  // 小象灯塔
  rider_daily: {
    title: '日维度骑手分析',
    scopeTag: '全城·日期',
    tone: 'lighthouse',
    desc: '商配送骑手日维度单量与人效分析',
  },
  xiaoxiang_rider_monthly: {
    title: '月维度骑手分析',
    scopeTag: '全城·按月',
    tone: 'lighthouse',
    desc: '商配送骑手月维度完成单量、准时率与服务指标分析',
  },
  rider_archive: {
    title: '骑手档案',
    scopeTag: '全城·快照',
    tone: 'lighthouse',
    desc: '灯塔全城骑手身份与站点归属快照',
  },
  detail_orders: {
    title: '配送订单明细',
    scopeTag: '全城·日期',
    tone: 'lighthouse',
    desc: '商配送逐单运单状态与时效距离表',
  },
  detail_kesu: {
    title: '配送客诉明细',
    scopeTag: '全城·日期',
    tone: 'lighthouse',
    desc: '商配送客户投诉、索赔与判责明细',
  },
  detail_reviews: {
    title: '配送评价明细',
    scopeTag: '全城·日期',
    tone: 'lighthouse',
    desc: '订单客户星级评价与好差评标签表',
  },
  rider_order_detail: {
    title: '骑手订单明细',
    scopeTag: '全城·日期',
    tone: 'lighthouse',
    desc: '灯塔周通知【商配送】骑手订单明细附件按数据日期区间合并',
  },
  xiaoxiang_attendance_detail: {
    title: '骑手出勤明细',
    scopeTag: '全城·日期',
    tone: 'lighthouse',
    desc: '灯塔「合作商数据下发」通知骑手出勤明细附件按数据日期区间合并',
  },
  xiaoxiang_penalty_detail: {
    title: '问题单扣罚',
    scopeTag: '全城·日期',
    tone: 'lighthouse',
    desc: '按违规日期分类输出问题单扣罚汇总与明细双表（含剔除看板与月维度准时率）',
  },
  xiaoxiang_penalty_raw: {
    title: '扣款明细',
    scopeTag: '全城·日期',
    tone: 'lighthouse',
    desc: '灯塔原生扣罚明细完整 28 列，与页面数据行完全一致，保留统一表头与排版',
  },
  xiaoxiang_activity_site: {
    title: '平台活动站维度',
    scopeTag: '全城·快照',
    tone: 'lighthouse',
    desc: '灯塔平台活动按站点汇总的全部活动报名进度与奖励金额',
  },
  xiaoxiang_activity_person: {
    title: '平台活动人维度',
    scopeTag: '全城·快照',
    tone: 'lighthouse',
    desc: '灯塔平台活动按骑手汇总的全部活动报名与奖励明细',
  },
};

export function getDatasetCardMeta(
  datasetId: string,
  rawLabel?: string,
  cfg: GlobalWorkbenchConfig = getGlobalWorkbenchConfig(),
): DatasetCardMeta {
  const cleanLabel = (rawLabel || datasetId)
    .replaceAll('白泽', '商翼')
    .replaceAll('小象灯塔', systemShortLabel('xiaoxiang'))
    .replaceAll('小象', '灯塔')
    .replace(/（灯塔）$/, '');
  const known = DATASET_CARD_META_MAP[datasetId];
  const baseMeta = known
    ? {
        title: known.title || cleanLabel,
        scopeTag: known.scopeTag,
        tone: known.tone,
        desc: known.desc,
      }
    : datasetId.startsWith('lcmdr_')
      ? {
          title: cleanLabel,
          scopeTag: '城市·全量',
          tone: 'full' as DatasetCardTone,
          desc: '新蓝橙系统人事与业务归档数据表',
        }
      : {
          title: cleanLabel,
          scopeTag: '城市·账期',
          tone: 'city' as DatasetCardTone,
          desc: '按所选城市与业务账期采集导出原表',
        };
  const resolved = resolveDatasetCardCopy(datasetId, baseMeta.title, baseMeta.desc, cfg);
  return {
    id: datasetId,
    title: resolved.title,
    scopeTag: baseMeta.scopeTag,
    tone: baseMeta.tone,
    desc: resolved.desc,
  };
}

export interface CalendarDayCell {
  dateStr: string;
  year: number;
  month: number;
  day: number;
  inCurrentMonth: boolean;
  isWeekend: boolean;
  isToday: boolean;
  isSelected: boolean;
  isRangeStart: boolean;
  isRangeEnd: boolean;
  isInRange: boolean;
  isDisabled: boolean;
}

export interface CalendarGridOptions {
  selectedDate?: string;
  todayDate?: string;
  rangeStart?: string;
  rangeEnd?: string;
  minDate?: string;
  maxDate?: string;
}

const WEEKDAY_NAMES_CN = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'] as const;

export function buildCalendarMonthGrid(
  year: number,
  month1Based: number,
  options: CalendarGridOptions = {},
): CalendarDayCell[] {
  const {
    selectedDate = '',
    todayDate = '',
    rangeStart = '',
    rangeEnd = '',
    minDate = '',
    maxDate = '',
  } = options;

  const firstOfMonth = new Date(Date.UTC(year, month1Based - 1, 1));
  // Convert Sunday=0..Saturday=6 into Monday=0..Sunday=6
  const startDowMondayBased = (firstOfMonth.getUTCDay() + 6) % 7;
  const gridStartDate = new Date(Date.UTC(year, month1Based - 1, 1 - startDowMondayBased));

  const validRange =
    /^\d{4}-\d{2}-\d{2}$/.test(rangeStart) &&
    /^\d{4}-\d{2}-\d{2}$/.test(rangeEnd) &&
    rangeStart <= rangeEnd;

  const cells: CalendarDayCell[] = [];
  for (let i = 0; i < 42; i++) {
    const d = new Date(gridStartDate.getTime() + i * 86400000);
    const cellYear = d.getUTCFullYear();
    const cellMonth = d.getUTCMonth() + 1;
    const cellDay = d.getUTCDate();
    const dateStr = `${cellYear}-${pad2(cellMonth)}-${pad2(cellDay)}`;
    const colIndex = i % 7;
    const inCurrentMonth = cellYear === year && cellMonth === month1Based;
    const isWeekend = colIndex === 5 || colIndex === 6;
    const isToday = Boolean(todayDate) && dateStr === todayDate;
    const isSelected = Boolean(selectedDate) && dateStr === selectedDate;
    const isRangeStart = validRange && dateStr === rangeStart;
    const isRangeEnd = validRange && dateStr === rangeEnd;
    const isInRange = validRange && dateStr >= rangeStart && dateStr <= rangeEnd;
    const isDisabled =
      (Boolean(minDate) && dateStr < minDate) ||
      (Boolean(maxDate) && dateStr > maxDate);

    cells.push({
      dateStr,
      year: cellYear,
      month: cellMonth,
      day: cellDay,
      inCurrentMonth,
      isWeekend,
      isToday,
      isSelected,
      isRangeStart,
      isRangeEnd,
      isInRange,
      isDisabled,
    });
  }

  return cells;
}

export interface CalendarMonthCell {
  monthStr: string;
  year: number;
  month: number;
  label: string;
  isCurrentMonth: boolean;
  isSelected: boolean;
  isInRange: boolean;
  isRangeStart: boolean;
  isRangeEnd: boolean;
  isDisabled: boolean;
}

export function buildCalendarYearMonths(
  year: number,
  options: {
    selectedMonth?: string;
    todayMonth?: string;
    rangeStartMonth?: string;
    rangeEndMonth?: string;
    minMonth?: string;
    maxMonth?: string;
  } = {},
): CalendarMonthCell[] {
  const {
    selectedMonth = '',
    todayMonth = '',
    rangeStartMonth = '',
    rangeEndMonth = '',
    minMonth = '',
    maxMonth = '',
  } = options;

  const validRange =
    /^\d{4}-\d{2}$/.test(rangeStartMonth) &&
    /^\d{4}-\d{2}$/.test(rangeEndMonth) &&
    rangeStartMonth <= rangeEndMonth;

  return Array.from({ length: 12 }, (_, idx) => {
    const month = idx + 1;
    const monthStr = `${year}-${pad2(month)}`;
    return {
      monthStr,
      year,
      month,
      label: `${month}月`,
      isCurrentMonth: Boolean(todayMonth) && monthStr === todayMonth,
      isSelected: Boolean(selectedMonth) && monthStr === selectedMonth,
      isRangeStart: validRange && monthStr === rangeStartMonth,
      isRangeEnd: validRange && monthStr === rangeEndMonth,
      isInRange: validRange && monthStr >= rangeStartMonth && monthStr <= rangeEndMonth,
      isDisabled:
        (Boolean(minMonth) && monthStr < minMonth) ||
        (Boolean(maxMonth) && monthStr > maxMonth),
    };
  });
}

export const LANORANGE_PARTNER_CITIES = [
  '北京',
  '潮州',
  '东莞',
  '广州',
  '惠州',
  '宁波',
  '泉州',
  '三亚',
  '汕头',
  '上海',
  '韶关',
  '深圳',
  '台州',
  '天津',
] as const;

const LANORANGE_CITY_SET = new Set<string>(LANORANGE_PARTNER_CITIES);

export function normalizeCityBaseName(name: string): string {
  return (name || '').trim().replace(/市$/, '');
}

export function isLanorangeCityName(name: string): boolean {
  return LANORANGE_CITY_SET.has(normalizeCityBaseName(name));
}

export function sortCitiesWithLanorangeFirst<T extends { name: string; disabled?: boolean }>(
  cities: readonly T[],
): T[] {
  return [...cities].sort((a, b) => {
    const aIsLanorange = isLanorangeCityName(a.name);
    const bIsLanorange = isLanorangeCityName(b.name);
    if (aIsLanorange !== bIsLanorange) {
      return aIsLanorange ? -1 : 1;
    }
    const aDisabled = Boolean(a.disabled);
    const bDisabled = Boolean(b.disabled);
    if (aDisabled !== bDisabled) {
      return aDisabled ? 1 : -1;
    }
    return 0;
  });
}

export function advanceCalendarRangeSelection(
  currentStart: string,
  currentEnd: string,
  clickedDate: string,
  step: 'start' | 'end',
): { start: string; end: string; nextStep: 'start' | 'end'; completed: boolean } {
  const date = (clickedDate || '').trim();
  if (!/^\d{4}-\d{2}-\d{2}$/.test(date)) {
    return {
      start: currentStart,
      end: currentEnd,
      nextStep: step,
      completed: false,
    };
  }
  if (step === 'start' || !/^\d{4}-\d{2}-\d{2}$/.test(currentStart)) {
    return {
      start: date,
      end: date,
      nextStep: 'end',
      completed: false,
    };
  }
  if (date < currentStart) {
    return {
      start: date,
      end: currentStart,
      nextStep: 'start',
      completed: true,
    };
  }
  return {
    start: currentStart,
    end: date,
    nextStep: 'start',
    completed: true,
  };
}

export function formatDateTriggerMeta(
  value: string,
  mode: 'date' | 'month' | 'range' = 'date',
  placeholder?: string,
  rangeStart?: string,
  rangeEnd?: string,
): { primaryText: string; badgeText: string; isEmpty: boolean } {
  if (mode === 'range') {
    const startTrimmed = (rangeStart || '').trim();
    const endTrimmed = (rangeEnd || '').trim();
    const validStart = /^\d{4}-\d{2}-\d{2}$/.test(startTrimmed);
    const validEnd = /^\d{4}-\d{2}-\d{2}$/.test(endTrimmed);
    if (!validStart || !validEnd || startTrimmed > endTrimmed) {
      return {
        primaryText: placeholder || '选择日期范围',
        badgeText: '',
        isEmpty: true,
      };
    }
    const span = computeDateRangeSpanDays(startTrimmed, endTrimmed);
    return {
      primaryText: `${startTrimmed} 至 ${endTrimmed}`,
      badgeText: span !== null ? `共 ${span} 天` : '',
      isEmpty: false,
    };
  }

  const trimmed = (value || '').trim();
  if (mode === 'month') {
    const match = /^(\d{4})-(\d{2})/.exec(trimmed);
    if (!match) {
      return {
        primaryText: placeholder || '选择月份',
        badgeText: '',
        isEmpty: true,
      };
    }
    return {
      primaryText: `${match[1]}年${match[2]}月`,
      badgeText: `${Number(match[2])}月`,
      isEmpty: false,
    };
  }

  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(trimmed);
  if (!match) {
    return {
      primaryText: placeholder || '选择日期',
      badgeText: '',
      isEmpty: true,
    };
  }
  const d = new Date(Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3])));
  const dow = Number.isNaN(d.getTime()) ? '' : WEEKDAY_NAMES_CN[d.getUTCDay()];
  return {
    primaryText: trimmed,
    badgeText: dow,
    isEmpty: false,
  };
}

export function computeDateRangeSpanDays(start?: string, end?: string): number | null {
  if (!start || !end) return null;
  if (!/^\d{4}-\d{2}-\d{2}$/.test(start) || !/^\d{4}-\d{2}-\d{2}$/.test(end)) return null;
  if (start > end) return null;
  const ms = Date.parse(`${end}T00:00:00Z`) - Date.parse(`${start}T00:00:00Z`);
  if (!Number.isFinite(ms) || ms < 0) return null;
  return Math.round(ms / 86400000) + 1;
}

export interface ExecutionRailSummaryInput {
  datasetsCount: number;
  cities: string[];
  start: string;
  end: string;
  selectedMonths?: string[];
  noCity: boolean;
  noDate: boolean;
  archiveOnly: boolean;
  xiaoxiangDated: boolean;
  xiaoxiangOnly: boolean;
  blueOnly: boolean;
  baizeOnly: boolean;
  payoutOnly?: boolean;
  payoutBoth?: boolean;
  abnormalRidersOnly?: boolean;
  generatedCount?: number;
  rawCount?: number;
  merchantOnly: boolean;
  merchantSnapshotOnly: boolean;
  invitationAllMonthsActive?: boolean;
  merchantDateValid: boolean;
  validDates: boolean;
  includeSeparation: boolean;
  excludeSeparation?: boolean;
  subitemCount: number;
  submitReady: boolean;
}

export interface ExecutionRailSummary {
  cityLabel: string;
  periodText: string;
  periodSpanBadge: string | null;
  thirdRowLabel: string;
  thirdRowValue: string;
  /** 预计任务量数值（纯数字或 `N × M`）；无有效选择时为空串，UI 显示「—」。 */
  estimateValue: string;
  /** 预计任务量单位（`批` / `份` / `类`）；与 `estimateValue` 同生同灭。 */
  estimateUnit: string;
  listFooterText: string;
  blockerHint: string;
}

export function buildExecutionRailSummary(input: ExecutionRailSummaryInput): ExecutionRailSummary {
  const {
    datasetsCount,
    cities,
    start,
    end,
    selectedMonths,
    noCity,
    noDate,
    archiveOnly,
    xiaoxiangDated,
    xiaoxiangOnly,
    blueOnly,
    baizeOnly,
    payoutOnly,
    payoutBoth,
    abnormalRidersOnly,
    generatedCount = 0,
    rawCount = datasetsCount,
    merchantOnly,
    merchantSnapshotOnly,
    invitationAllMonthsActive,
    merchantDateValid,
    validDates,
    includeSeparation,
    excludeSeparation,
    subitemCount,
    submitReady,
  } = input;

  const isPayoutAny = Boolean(baizeOnly || payoutBoth || payoutOnly);

  const cityLabel = abnormalRidersOnly
    ? '全部城市（全量）'
    : cities.length > 0
      ? `${cities.slice(0, 3).join('、')}${cities.length > 3 ? ` 等 ${cities.length} 城` : ''}`
      : archiveOnly
        ? '全部站点快照'
        : xiaoxiangDated
          ? '账号全量（未选城市）'
          : baizeOnly || payoutOnly
            ? '全部站点（商翼全量）'
            : blueOnly
              ? '全部城市（全量）'
              : '未选择城市';

  const isSnapshotScope = isPayoutAny || noDate || Boolean(abnormalRidersOnly);
  const spanDays = !isSnapshotScope ? computeDateRangeSpanDays(start, end) : null;
  const sortedMonths = selectedMonths ? [...new Set(selectedMonths)].sort() : [];

  let periodText = '全量实时快照';
  let periodSpanBadge: string | null = '不限账期';

  if (abnormalRidersOnly) {
    periodText = '全量最新档案';
    periodSpanBadge = '不限账期';
  } else if (invitationAllMonthsActive) {
    periodText = '全部月份（按发放月分列）';
    periodSpanBadge = '不限月份';
  } else if (!isSnapshotScope) {
    if (sortedMonths.length > 1) {
      if (blueOnly || !areMonthsContiguous(sortedMonths)) {
        periodText = sortedMonths.join('、');
        periodSpanBadge = `共 ${sortedMonths.length} 个月`;
      } else {
        periodText = start.slice(0, 4) === end.slice(0, 4) ? `${start} ~ ${end.slice(5)}` : `${start} ~ ${end}`;
        periodSpanBadge = spanDays ? `${sortedMonths.length}个月 · ${spanDays}天` : `共 ${sortedMonths.length} 个月`;
      }
    } else if (!start || !end) {
      periodText = '待选择账期';
      periodSpanBadge = null;
    } else if (start === end) {
      periodText = start;
      periodSpanBadge = '单日';
    } else if (start.slice(0, 4) === end.slice(0, 4)) {
      periodText = `${start} ~ ${end.slice(5)}`;
      periodSpanBadge = spanDays ? `共 ${spanDays} 天` : null;
    } else {
      periodText = `${start} ~ ${end}`;
      periodSpanBadge = spanDays ? `共 ${spanDays} 天` : null;
    }
  }

  let thirdRowLabel = '站点规则';
  let thirdRowValue = '排除取分离';

  if (abnormalRidersOnly) {
    thirdRowLabel = '交付规格';
    thirdRowValue = '1 份全城整理表';
  } else if (!noCity && !xiaoxiangOnly && !isPayoutAny) {
    thirdRowLabel = '站点规则';
    thirdRowValue = merchantOnly ? '全部站点' : excludeSeparation !== undefined ? (excludeSeparation ? '排除取分离' : '全部站点（含取分离）') : includeSeparation ? '仅取分离' : '排除取分离';
  } else {
    thirdRowLabel = '交付规格';
    thirdRowValue = baizeOnly || payoutOnly
      ? '单份全量原表'
      : blueOnly
        ? `每类 1 份汇总表`
        : archiveOnly
          ? '全城骑手档案快照'
          : `按账期合并导出`;
  }

  let listFooterText = '';
  if (datasetsCount > 0) {
    if (abnormalRidersOnly) {
      listFooterText = '异常名单 · 固定全城全量导出';
    } else if (baizeOnly || payoutOnly) {
      listFooterText = '白泽商翼全量员工档案 · 独立归档';
    } else if (xiaoxiangOnly) {
      listFooterText = cities.length > 0
        ? `已选 ${datasetsCount} 类灯塔资料 · 已选 ${cities.length} 城`
        : `已选 ${datasetsCount} 类灯塔资料 · 全城自动覆盖`;
    } else if (blueOnly) {
      listFooterText = `已选 ${datasetsCount} 类新蓝橙资料 · 按授权城市直连`;
    } else if (merchantOnly) {
      listFooterText = `已选 ${datasetsCount} 类商家资料 · ${cities.length || 0} 城全部站点`;
    } else if (generatedCount > 0 && rawCount > 0) {
      listFooterText = cities.length > 0
        ? `已选 ${rawCount} 类资料 + ${generatedCount} 份报表 · 将自动分批提交`
        : `已选 ${rawCount} 类资料 + ${generatedCount} 份报表 · 待选择处理城市`;
    } else if (generatedCount > 0) {
      listFooterText = cities.length > 0
        ? `已选 ${generatedCount} 份业务报表 · 预计 ${subitemCount} 个生成子项`
        : `已选 ${generatedCount} 份业务报表 · 待选择处理城市`;
    } else {
      listFooterText = cities.length > 0
        ? `已选 ${datasetsCount} 类资料 · 预计 ${subitemCount} 个采集子项`
        : `已选 ${datasetsCount} 类资料 · 待选择处理城市`;
    }
  }

  let blockerHint = '';
  if (!submitReady) {
    if (datasetsCount === 0) {
      blockerHint = isPayoutAny ? '请先在左侧选择至少 1 个发薪平台' : '请先在左侧勾选需要采集的资料';
    } else if (!noCity && cities.length === 0) {
      blockerHint = '请至少选择 1 个处理城市';
    } else if (merchantOnly && !merchantSnapshotOnly && !merchantDateValid) {
      blockerHint = '出勤明细请选择最近 90 天内、早于今天的起止日期';
    } else if (!noDate && !validDates) {
      blockerHint = '开始日期不能晚于结束日期';
    }
  }

  // 预计任务量（US-1.2）：快照类恒为 1 批/份；城市×资料类按 资料数 × 城市数 估；
  // 全量覆盖类（无城市维度）按资料数估；无有效选择时留空串，由 UI 渲染「—」，不显示 0。
  let estimateValue = '';
  let estimateUnit = '';
  if (datasetsCount > 0) {
    if (isPayoutAny) {
      estimateValue = '1';
      estimateUnit = '批';
    } else if (abnormalRidersOnly || archiveOnly) {
      estimateValue = '1';
      estimateUnit = '份';
    } else if (noCity) {
      estimateValue = String(datasetsCount);
      estimateUnit = '类';
    } else if (cities.length > 0) {
      estimateValue = `${datasetsCount} × ${cities.length}`;
      estimateUnit = '份';
    }
  }

  return {
    cityLabel,
    periodText,
    periodSpanBadge,
    thirdRowLabel,
    thirdRowValue,
    estimateValue,
    estimateUnit,
    listFooterText,
    blockerHint,
  };
}

export type FengshenDatasetCategoryId = 'all' | 'settlement' | 'attendance' | 'orders' | 'profile';

export interface FengshenDatasetCategoryDef {
  id: FengshenDatasetCategoryId;
  label: string;
  datasetIds: string[];
}

export const FENGSHEN_DATASET_CATEGORIES: FengshenDatasetCategoryDef[] = [
  { id: 'all', label: '全部资料', datasetIds: [] },
  { id: 'settlement', label: '账单结算', datasetIds: ['delivery_fee', 'penalty', 'rider_monthly', 'receive_account', 'salary_plan_binding'] },
  { id: 'attendance', label: '明细与出勤', datasetIds: ['rider_detail', 'attendance_detail', 'invitation_records', 'offline_referrals', 'rider_activity_detail'] },
  { id: 'orders', label: '风控与运单', datasetIds: ['fraud', 'delivery_waybill'] },
  { id: 'profile', label: '档案与物资', datasetIds: ['rider_info', 'goods_rent'] },
];

const FENGSHEN_REPORT_ORDER = ['payment_binding', 'abnormal_followup', 'deduction_rebind', 'abnormal_riders', 'problem'];

export function sortFengshenDatasetsWithReportsLast<T extends { id: string }>(datasets: T[]): T[] {
  const reportIndex = new Map(FENGSHEN_REPORT_ORDER.map((id, index) => [id, index]));
  const raw = datasets.filter(item => !reportIndex.has(item.id));
  const reports = datasets
    .filter(item => reportIndex.has(item.id))
    .sort((a, b) => (reportIndex.get(a.id) ?? 99) - (reportIndex.get(b.id) ?? 99));
  return [...raw, ...reports];
}

export function filterFengshenDatasetsByCategory<T extends { id: string }>(
  datasets: T[],
  category: FengshenDatasetCategoryId,
): T[] {
  const ordered = sortFengshenDatasetsWithReportsLast(datasets);
  if (category === 'all') return ordered;
  const def = FENGSHEN_DATASET_CATEGORIES.find(item => item.id === category);
  if (!def || def.datasetIds.length === 0) return ordered;
  const allowed = new Set(def.datasetIds);
  return ordered.filter(item => allowed.has(item.id));
}

export function countFengshenDatasetsByCategory(
  datasets: { id: string }[],
  category: FengshenDatasetCategoryId,
): number {
  return filterFengshenDatasetsByCategory(datasets, category).length;
}

export interface SystemResourceStatsInput {
  sysCpu?: number;
  sysMemRatio?: number;
  procMem?: number;
  cpuCores?: number;
  usedMemGb?: number;
  totalMemGb?: number;
}

export interface SystemResourceStatsView {
  cpuPercent: number;
  cpuText: string;
  memPercent: number;
  memText: string;
  procMemMb: number;
  cpuCores: number;
  memDetailText: string;
  level: 'normal' | 'warn' | 'high';
  statusText: string;
}

export function formatSystemResourceStats(
  raw?: SystemResourceStatsInput | null,
): SystemResourceStatsView {
  const clampPct = (val: unknown, fallback: number) => {
    const num = Number(val);
    if (!Number.isFinite(num)) return fallback;
    return Math.min(100, Math.max(0, Number(num.toFixed(1))));
  };
  const cpuPercent = clampPct(raw?.sysCpu, 14.2);
  const memPercent = clampPct(raw?.sysMemRatio, 41.8);
  const procMemRaw = Number(raw?.procMem);
  const procMemMb =
    Number.isFinite(procMemRaw) && procMemRaw > 0 ? Math.round(procMemRaw) : 136;
  const coresRaw = Number(raw?.cpuCores);
  const cpuCores = Number.isFinite(coresRaw) && coresRaw > 0 ? Math.round(coresRaw) : 4;
  const totalGbRaw = Number(raw?.totalMemGb);
  const usedGbRaw = Number(raw?.usedMemGb);
  const totalMemGb =
    Number.isFinite(totalGbRaw) && totalGbRaw > 0 ? Number(totalGbRaw.toFixed(1)) : 16;
  const usedMemGb =
    Number.isFinite(usedGbRaw) && usedGbRaw >= 0
      ? Number(usedGbRaw.toFixed(1))
      : Number(((totalMemGb * memPercent) / 100).toFixed(1));

  let level: 'normal' | 'warn' | 'high' = 'normal';
  let statusText = '负载正常';
  if (cpuPercent >= 85 || memPercent >= 88) {
    level = 'high';
    statusText = '高负载';
  } else if (cpuPercent >= 65 || memPercent >= 75) {
    level = 'warn';
    statusText = '负载偏高';
  }

  return {
    cpuPercent,
    cpuText: `${cpuPercent.toFixed(1)}%`,
    memPercent,
    memText: `${memPercent.toFixed(1)}%`,
    procMemMb,
    cpuCores,
    memDetailText: `${usedMemGb}/${totalMemGb} GB`,
    level,
    statusText,
  };
}



