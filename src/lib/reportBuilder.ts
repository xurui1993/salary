import {
  areMonthsContiguous,
  buildMultiMonthRunRanges,
  resolveYesterdayDate,
  selectSingleMonth,
  type MonthRunChunk,
} from './workbench';

export interface ReportDefinition {
  id: string;
  label: string;
  scope: 'all' | 'all_month' | 'city_month' | 'city_range';
  description?: string;
  systems?: string[];
  sources: string[];
  station_rule?: 'separation' | 'none' | string;
}

export interface ReportMonthOption {
  month: string;
  label: string;
  shortTag: string;
  start: string;
  end: string;
}

function pad2(n: number): string {
  return String(n).padStart(2, '0');
}

function validDate(value: string): boolean {
  return (
    /^\d{4}-\d{2}-\d{2}$/.test(value) &&
    Number.isFinite(Date.parse(`${value}T00:00:00Z`)) &&
    new Date(`${value}T00:00:00Z`).toISOString().slice(0, 10) === value
  );
}

export function monthBounds(month: string): { start: string; end: string } | null {
  if (!/^\d{4}-(0[1-9]|1[0-2])$/.test(month)) return null;
  const [year, m] = month.split('-').map(Number);
  const lastDay = new Date(Date.UTC(year, m, 0)).getUTCDate();
  return { start: `${month}-01`, end: `${month}-${pad2(lastDay)}` };
}

export function computeOrderWindowBounds(
  today: string,
  windowDays = 60,
): { earliest: string; latest: string } {
  const safeDays = Math.max(1, Math.floor(windowDays || 60));
  if (!validDate(today)) {
    return { earliest: today || '', latest: today || '' };
  }
  const latest = resolveYesterdayDate(today);
  const earliestDate = new Date(`${today}T00:00:00Z`);
  earliestDate.setUTCDate(earliestDate.getUTCDate() - safeDays + 1);
  const earliest = earliestDate.toISOString().slice(0, 10);
  return {
    earliest: earliest > latest ? latest : earliest,
    latest,
  };
}

export function isWithinOrderWindow(
  start: string,
  end: string,
  today: string,
  windowDays = 60,
): boolean {
  if (!validDate(start) || !validDate(end) || start > end) return false;
  if (!validDate(today)) return true;
  const { earliest, latest } = computeOrderWindowBounds(today, windowDays);
  return start >= earliest && end <= latest;
}

export function reportRange(
  report: ReportDefinition | undefined | null,
  start: string,
  end: string,
  today?: string,
): { start: string; end: string; months: number } | null {
  if (!report || !['all', 'all_month', 'city_month', 'city_range'].includes(report.scope)) return null;
  if (report.scope === 'all') return { start: '', end: '', months: 0 };
  if (!validDate(start) || !validDate(end) || start > end) return null;
  const maxDate = today && validDate(today) ? resolveYesterdayDate(today) : '';
  if (report.scope === 'city_range') {
    return maxDate && end > maxDate ? null : { start, end, months: 0 };
  }
  const first = start.slice(0, 7);
  const last = end.slice(0, 7);
  if (maxDate && last > maxDate.slice(0, 7)) return null;
  const [year, month] = last.split('-').map(Number);
  const lastDay = new Date(Date.UTC(year, month, 0)).getUTCDate();
  const [firstYear, firstMonth] = first.split('-').map(Number);
  const months = (year - firstYear) * 12 + month - firstMonth + 1;
  if (months > 1200) return null;
  const lastDate = `${last}-${pad2(lastDay)}`;
  return {
    start: `${first}-01`,
    end: maxDate && lastDate > maxDate ? maxDate : lastDate,
    months,
  };
}

export function resolveReportMonthBounds(
  month: string,
  today?: string,
): { start: string; end: string } | null {
  const bounds = monthBounds(month);
  if (!bounds) return null;
  if (today && validDate(today)) {
    const maxDate = resolveYesterdayDate(today);
    const maxMonth = maxDate.slice(0, 7);
    if (month > maxMonth) return null;
    if (month === maxMonth && bounds.end > maxDate) {
      return { start: bounds.start, end: maxDate };
    }
  }
  return bounds;
}

export function buildRecentReportMonths(today: string, count = 3): ReportMonthOption[] {
  const anchor = validDate((today || '').trim()) ? resolveYesterdayDate(today) : (today || '').trim();
  const match = /^(\d{4})-(\d{2})/.exec(anchor);
  const year = match ? Number(match[1]) : 2026;
  const month = match ? Number(match[2]) : 1;
  const todayMonth = /^\d{4}-\d{2}/.test((today || '').trim()) ? today.trim().slice(0, 7) : `${year}-${pad2(month)}`;
  const safeCount = Math.max(1, count);

  return Array.from({ length: safeCount }, (_, index) => {
    const date = new Date(Date.UTC(year, month - 1 - index, 1));
    const y = date.getUTCFullYear();
    const m = date.getUTCMonth() + 1;
    const ym = `${y}-${pad2(m)}`;
    const bounds = resolveReportMonthBounds(ym, today) || monthBounds(ym)!;
    const monthDiff =
      (Number(todayMonth.slice(0, 4)) - y) * 12 + (Number(todayMonth.slice(5, 7)) - m);
    const shortTag = monthDiff === 0 ? '本月' : monthDiff === 1 ? '上月' : `前${monthDiff}月`;
    return {
      month: ym,
      label: `${y}年${pad2(m)}月`,
      shortTag,
      start: bounds.start,
      end: bounds.end,
    };
  });
}

export function selectReportMonthRange(
  currentStart: string,
  currentEnd: string,
  clickedMonth: string,
  mode: 'single' | 'range',
  allowedMonths: string[],
  today?: string,
): { start: string; end: string } | null {
  if (!allowedMonths.includes(clickedMonth)) return null;
  const clickedBounds = resolveReportMonthBounds(clickedMonth, today);
  if (!clickedBounds) return null;

  if (mode === 'single') {
    return clickedBounds;
  }

  const startYm = /^\d{4}-\d{2}/.test(currentStart) ? currentStart.slice(0, 7) : '';
  const endYm = /^\d{4}-\d{2}/.test(currentEnd) ? currentEnd.slice(0, 7) : '';
  const hasSingleValidSelection =
    startYm &&
    endYm &&
    startYm === endYm &&
    allowedMonths.includes(startYm);

  if (hasSingleValidSelection && clickedMonth !== startYm) {
    const first = startYm < clickedMonth ? startYm : clickedMonth;
    const last = startYm < clickedMonth ? clickedMonth : startYm;
    const firstBounds = resolveReportMonthBounds(first, today);
    const lastBounds = resolveReportMonthBounds(last, today);
    if (firstBounds && lastBounds) {
      return { start: firstBounds.start, end: lastBounds.end };
    }
  }

  return clickedBounds;
}

export function deriveSelectedMonthsFromRange(
  start: string,
  end: string,
  allowedMonths: string[],
): string[] {
  if (!validDate(start) || !validDate(end) || start > end) return [];
  const firstYm = start.slice(0, 7);
  const lastYm = end.slice(0, 7);
  return [...new Set(allowedMonths)]
    .filter(m => m >= firstYm && m <= lastYm)
    .sort();
}

export function toggleReportMonthSelection(
  currentMonths: string[],
  targetMonth: string,
  allowedMonths: string[],
): string[] {
  return selectSingleMonth(targetMonth, allowedMonths, currentMonths);
}

export function buildReportMonthChunks(
  selectedMonths: string[],
  today: string,
): MonthRunChunk[] {
  return buildMultiMonthRunRanges(selectedMonths, today, { capAtYesterday: true });
}

export function toggleReportSelection(
  selectedIds: string[],
  id: string,
  orderedReportIds?: string[],
): string[] {
  const exists = selectedIds.includes(id);
  const next = exists
    ? selectedIds.filter(item => item !== id)
    : [...selectedIds, id];
  if (!orderedReportIds?.length) return next;
  const orderMap = new Map(orderedReportIds.map((rid, idx) => [rid, idx]));
  return [...next].sort(
    (a, b) => (orderMap.get(a) ?? Number.MAX_SAFE_INTEGER) - (orderMap.get(b) ?? Number.MAX_SAFE_INTEGER),
  );
}

export interface SelectedReportsScopeSummary {
  needsCity: boolean;
  needsDate: boolean;
  needsSeparation: boolean;
  allGlobal: boolean;
  systems: string[];
  sources: string[];
  effectiveScope: 'none' | 'all' | 'city_month' | 'city_range';
  range: { start: string; end: string; months: number } | null;
  selectedMonths: string[];
  monthChunks: MonthRunChunk[];
  contiguousMonths: boolean;
}

export function summarizeSelectedReportsScope(
  selectedReports: ReportDefinition[],
  start: string,
  end: string,
  today?: string,
  selectedMonths?: string[],
): SelectedReportsScopeSummary {
  const sortedMonths = selectedMonths
    ? [...new Set(selectedMonths.filter(m => /^\d{4}-\d{2}$/.test(m)))].sort()
    : [];
  const rawMonthChunks = sortedMonths.length > 0 ? buildReportMonthChunks(sortedMonths, today || '') : [];
  const contiguousMonths = areMonthsContiguous(sortedMonths);

  if (!selectedReports.length) {
    return {
      needsCity: false,
      needsDate: false,
      needsSeparation: false,
      allGlobal: false,
      systems: [],
      sources: [],
      effectiveScope: 'none',
      range: null,
      selectedMonths: sortedMonths,
      monthChunks: rawMonthChunks,
      contiguousMonths,
    };
  }
  const scopedReports = selectedReports.filter(report => report.scope !== 'all');
  const needsCity = selectedReports.some(report => report.scope === 'city_month' || report.scope === 'city_range');
  const needsDate = scopedReports.length > 0;
  const needsSeparation = scopedReports.some(report => report.station_rule === 'separation');
  const allGlobal = !needsCity;
  const systems = Array.from(
    new Set(selectedReports.flatMap(report => report.systems || [])),
  );
  const sources = Array.from(
    new Set(selectedReports.flatMap(report => report.sources || [])),
  );
  const primaryScoped = scopedReports[0];
  const effectiveScope: SelectedReportsScopeSummary['effectiveScope'] = primaryScoped
    ? (primaryScoped.scope === 'all_month' ? 'city_month' : primaryScoped.scope)
    : 'all';
  const monthChunks =
    primaryScoped?.scope === 'city_month' || primaryScoped?.scope === 'all_month'
      ? rawMonthChunks
      : [];
  const range = primaryScoped
    ? (primaryScoped.scope === 'city_month' || primaryScoped.scope === 'all_month') && monthChunks.length > 0
      ? {
          start: monthChunks[0].start,
          end: monthChunks[monthChunks.length - 1].end,
          months: sortedMonths.length,
        }
      : reportRange(primaryScoped, start, end, today)
    : reportRange(selectedReports[0], start, end, today);

  return {
    needsCity,
    needsDate,
    needsSeparation,
    allGlobal,
    systems,
    sources,
    effectiveScope,
    range,
    selectedMonths: sortedMonths,
    monthChunks,
    contiguousMonths,
  };
}

export type FollowupMode = 'fulltime' | 'parttime';

export interface GenerateRunPayload {
  task_kind: 'generate';
  generation_target: string;
  datasets: string[];
  cities: string[];
  start: string;
  end: string;
  include_separation?: boolean;
  exclude_separation?: boolean;
  refresh_history?: boolean;
  followup_mode?: FollowupMode;
}

export interface GenerateBatchOptions {
  includeSeparation?: boolean;
  excludeSeparation?: boolean;
  refreshHistory?: boolean;
  selectedMonths?: string[];
  followupMode?: FollowupMode;
}

export function buildGenerateBatchPayloads(
  selectedReports: ReportDefinition[],
  cities: string[],
  start: string,
  end: string,
  today: string,
  optionsOrIncludeSeparation: boolean | GenerateBatchOptions = false,
): GenerateRunPayload[] {
  const options: GenerateBatchOptions =
    typeof optionsOrIncludeSeparation === 'boolean'
      ? { includeSeparation: optionsOrIncludeSeparation }
      : optionsOrIncludeSeparation;

  const chunks = options.selectedMonths?.length
    ? buildReportMonthChunks(options.selectedMonths, today)
    : [];

  const payloads: GenerateRunPayload[] = [];
  for (const report of selectedReports) {
    const isAll = report.scope === 'all';
    const separationField: Partial<GenerateRunPayload> =
      report.station_rule === 'separation' && !isAll
        ? options.excludeSeparation !== undefined
          ? { exclude_separation: options.excludeSeparation }
          : options.includeSeparation
            ? { include_separation: true }
            : {}
        : {};
    const refreshField: Partial<GenerateRunPayload> =
      report.id === 'problem' && options.refreshHistory ? { refresh_history: true } : {};
    const followupModeField: Partial<GenerateRunPayload> =
      report.id === 'abnormal_followup' && options.followupMode === 'parttime'
        ? { followup_mode: 'parttime' }
        : {};

    if (isAll) {
      payloads.push({
        task_kind: 'generate',
        generation_target: report.id,
        datasets: [report.id],
        cities: ['全部城市'],
        start: today,
        end: today,
      });
      continue;
    }

    const targetCities =
      report.scope === 'all_month'
        ? (cities.length > 0 ? [...cities] : ['全部城市'])
        : [...cities];
    if ((report.scope === 'city_month' || report.scope === 'all_month') && chunks.length > 0) {
      for (const chunk of chunks) {
        payloads.push({
          task_kind: 'generate',
          generation_target: report.id,
          datasets: [report.id],
          cities: targetCities,
          start: chunk.start,
          end: chunk.end,
          ...separationField,
          ...followupModeField,
        });
      }
      continue;
    }

    const computed = reportRange(report, start, end, today);
    payloads.push({
      task_kind: 'generate',
      generation_target: report.id,
      datasets: [report.id],
      cities: targetCities,
      start: computed?.start || start,
      end: computed?.end || end,
      ...separationField,
      ...refreshField,
      ...followupModeField,
    });
  }
  return payloads;
}

export const DEFAULT_REPORT_DEFINITIONS: ReportDefinition[] = [
  {
    id: 'payment_binding',
    label: '支付绑定',
    scope: 'city_month',
    description: '自动关联风神收薪绑定与蓝橙、白泽商翼档案，输出周期内有单支付绑定表及多城汇总。',
    systems: ['风神', '蓝橙', '商翼'],
    sources: [],
    station_rule: 'separation',
  },
  {
    id: 'abnormal_followup',
    label: '异常跟进骑手',
    scope: 'city_month',
    description: '以支付绑定为基准，关联物资租用、月度 UB 账单、蓝橙价格与骑手档案，定位异常待跟进名单。',
    systems: ['风神', '蓝橙', '商翼'],
    sources: [],
    station_rule: 'separation',
  },
  {
    id: 'xiaoxiang_abnormal_followup',
    label: '小象异常跟进',
    scope: 'all_month',
    description: '联合采集小象骑手档案、日维度分析与蓝橙、商翼资料，按城市生成小象异常骑手跟进明细表及汇总表。',
    systems: ['灯塔', '蓝橙', '商翼'],
    sources: ['骑手档案（小象灯塔）', '日维度骑手分析（小象灯塔）', '蓝橙兼职价格档案', '蓝橙骑手档案', '商翼员工资料（全量）'],
    station_rule: 'none',
  },
  {
    id: 'abnormal_riders',
    label: '异常名单',
    scope: 'all',
    description: '自动汇总蓝橙 5 类离职、请假与骑手档案，无需风神登录即可生成全城异常名单工作簿。',
    systems: ['蓝橙'],
    sources: [],
    station_rule: 'none',
  },
  {
    id: 'problem',
    label: '问题单',
    scope: 'city_range',
    description: '按城市与日期范围采集风神问题单并过滤取分离站点，生成问题单汇总与明细工作簿。',
    systems: ['风神'],
    sources: ['风神问题单（按城市日期范围采集并应用取分离站点过滤）'],
    station_rule: 'separation',
  },
];

export function mergeAvailableReports(
  availableGenerators: ReportDefinition[] = [],
): ReportDefinition[] {
  const byId = new Map<string, ReportDefinition>();
  for (const def of DEFAULT_REPORT_DEFINITIONS) {
    byId.set(def.id, { ...def });
  }
  for (const gen of availableGenerators) {
    const existing = byId.get(gen.id);
    if (existing) {
      byId.set(gen.id, {
        ...existing,
        ...gen,
        label: existing.label,
        description: existing.description || gen.description,
        systems: gen.systems?.length ? gen.systems : existing.systems,
        sources: gen.sources?.length ? gen.sources : existing.sources,
      });
    } else {
      byId.set(gen.id, gen);
    }
  }
  return Array.from(byId.values());
}

export function resolveReportDefinitions(
  selectedIds: string[],
  availableGenerators: ReportDefinition[] = [],
): ReportDefinition[] {
  const merged = mergeAvailableReports(availableGenerators);
  const byId = new Map(merged.map(def => [def.id, def]));
  return selectedIds
    .map(id => byId.get(id))
    .filter((def): def is ReportDefinition => Boolean(def));
}

export interface UnifiedDownloadSubmissionInput<T extends { task_kind?: 'download' | 'generate'; datasets: string[]; cities: string[]; start: string; end: string }> {
  selectedDatasets: string[];
  availableGenerators?: ReportDefinition[];
  rawSelection: T;
  rawMonthChunks?: MonthRunChunk[];
  isMultiBatchRawMonth?: boolean;
  cities: string[];
  start: string;
  end: string;
  today: string;
  excludeSeparation: boolean;
  followupMode?: FollowupMode;
  selectedMonths?: string[];
  isGeneratorFn: (id: string) => boolean;
}

export function buildUnifiedSubmissionPayloads<
  T extends { task_kind?: 'download' | 'generate'; datasets: string[]; cities: string[]; start: string; end: string },
>(input: UnifiedDownloadSubmissionInput<T>): Array<T | GenerateRunPayload> {
  const {
    selectedDatasets,
    availableGenerators = [],
    rawSelection,
    rawMonthChunks = [],
    isMultiBatchRawMonth = false,
    cities,
    start,
    end,
    today,
    excludeSeparation,
    followupMode,
    selectedMonths,
    isGeneratorFn,
  } = input;

  const rawDatasets = selectedDatasets.filter(id => !isGeneratorFn(id));
  const generatorIds = selectedDatasets.filter(id => isGeneratorFn(id));

  const payloads: Array<T | GenerateRunPayload> = [];

  if (rawDatasets.length > 0) {
    if (isMultiBatchRawMonth && rawMonthChunks.length > 1) {
      for (const chunk of rawMonthChunks) {
        payloads.push({
          ...rawSelection,
          task_kind: 'download',
          datasets: rawDatasets,
          start: chunk.start,
          end: chunk.end,
        });
      }
    } else {
      payloads.push({
        ...rawSelection,
        task_kind: 'download',
        datasets: rawDatasets,
      });
    }
  }

  if (generatorIds.length > 0) {
    const reportDefs = resolveReportDefinitions(generatorIds, availableGenerators);
    const reportPayloads = buildGenerateBatchPayloads(
      reportDefs,
      cities,
      start,
      end,
      today,
      { excludeSeparation, selectedMonths, followupMode },
    );
    payloads.push(...reportPayloads);
  }

  return payloads;
}
