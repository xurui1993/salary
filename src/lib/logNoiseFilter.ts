/**
 * 统一的日志降噪与耗时格式化工具，覆盖执行动态、下载中心、价格重刷、手动终端等所有日志入口。
 */

export interface GenericLogEntry {
  text?: string;
  msg?: string;
  message?: string;
  level?: string;
  time?: string;
  timestamp?: string;
  count?: number;
}

const LOW_SIGNAL_EXACT = new Set([
  '正在准备资料',
  '正在准备本任务资料',
  '正在处理',
  '准备中',
  '排队中',
  '等待下载',
  '正在开始薪资核算...',
  '正在开始薪资核算…',
  '开始核算',
  '正在准备核算环境',
  '已加入核算队列，即将开始执行',
  '轮到本批次，开始准备核算资料',
  '正在解析【蓝橙价格提审】文件...',
  '正在打开【工资表工作薄】进行单价替换...',
  '正在解析【问题单剔除工作薄】...',
  '正在打开【工资表工作薄】执行跨表匹配剔除...',
]);

const LOW_SIGNAL_PATTERNS: RegExp[] = [
  // 资料中间阶段重复刷屏：【配送费 · 普通站点】正在下载 / 等待来源平台登录 / 校验文件 / 保存文件 / 生成支付绑定
  /^【[^】]+】\s*(?:等待来源平台登录|等待平台登录|准备中|排队中|正在下载|校验文件|生成支付绑定|保存文件|提交导出|等待平台生成文件|文件已下载，等待校验|正在整理资料|正在准备关联来源资料|等待采集资源)$/,
  // 队列重复写入的 current_action：骑手支付绑定：正在下载 / 准备中 / 校验文件
  /^[^：:\n]{1,24}[：:]\s*(?:准备中|排队中|正在下载|校验文件|生成支付绑定|保存文件|提交导出|等待平台生成文件|正在整理资料|正在获取|正在准备关联来源资料)$/,
  // 下载中心低价值轮询/过渡/单城过程刷屏提示
  /^(?:\[(?:导出|进度|等待|调度)\]\s*)?(?:导出进行中|进行中，请等待|正在等待其他采集任务结束|正在等待当前登录操作结束|已进入下载队列|开始准备下载|下载任务已排队)/,
  /^\[资料\]\s*\[(?:下载|提示)\]\s*(?:正在通过|当前白泽账号无)/,
  /^\[格式化\]\s*.*保留\s*\d+\s*列并统一日期格式/,
  /^\[汇总\]\s*(?:各城市成品已提交|正在生成多城市)/,
  // 核算启动阶段与「核算范围：城市 / 周期 / 申请数」重复的碎片行
  /^识别为【(?:普通城市|小象超市)】目录(?:（.*）)?$/,
  /^(?:结算方式|已识别城市)[：:]/,
  /^核算范围[：:][^/]+·[^/]+$/,
  // 价格重刷旧版无意义技术细节
  /^(?:->\s*)?最新价格档案解析成功\s*\(新主键:/,
  /^开始自动拉取新蓝橙最新兼职价格档案/,
  /^已拉取新蓝橙最新兼职价格档案（[^）]+），开始比对并更新工资表$/,
  /^蓝橙单价重刷全部完成！新文件已覆盖:/,
  /^源头合集已归档至【剔除源头】子表中/,
];

export function isNoiseLogText(rawText: string, level?: string): boolean {
  const lvl = String(level || '').toUpperCase();
  // 错误日志永不过滤
  if (lvl.includes('ERR')) return false;
  const text = String(rawText || '')
    .replace(/^\s*(?:(?:>>>?|->|→)\s*)+/, '')
    .replace(/[\u{1F300}-\u{1FAFF}\u2600-\u27BF]/gu, '')
    .trim();
  if (!text) return true;
  if (LOW_SIGNAL_EXACT.has(text)) return true;
  return LOW_SIGNAL_PATTERNS.some(re => re.test(text));
}

export function filterHighValueLogs<T extends GenericLogEntry>(entries: T[]): T[] {
  const result: T[] = [];
  let seenWaitingLogin = false;
  for (const item of entries || []) {
    const text = String(item.text ?? item.message ?? item.msg ?? '').trim();
    if (!text) continue;
    if (isNoiseLogText(text, item.level)) continue;
    // 「等待平台登录」整次任务只保留首次，避免刷屏
    if (/^等待.*登录$/.test(text)) {
      if (seenWaitingLogin) continue;
      seenWaitingLogin = true;
    }
    const prev = result[result.length - 1];
    const prevText = prev ? String(prev.text ?? prev.message ?? prev.msg ?? '').trim() : '';
    if (prev && prevText === text && (prev.level || '') === (item.level || '')) {
      continue;
    }
    result.push(item);
  }
  return result;
}

export function formatDurationCompact(seconds?: number | null): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds) || seconds < 0) {
    return '—';
  }
  if (seconds < 0.05) return '<0.1s';
  if (seconds < 60) return `${seconds.toFixed(1)}s`;
  const mins = Math.floor(seconds / 60);
  const secs = Math.round(seconds % 60);
  if (mins < 60) return secs > 0 ? `${mins}分${secs}秒` : `${mins}分`;
  const hrs = Math.floor(mins / 60);
  const remMins = mins % 60;
  return `${hrs}时${remMins}分`;
}
