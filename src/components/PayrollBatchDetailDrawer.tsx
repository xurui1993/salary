import React, { useEffect, useState } from 'react';
import {
  AlertTriangle,
  Check,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  Copy,
  Download,
  ExternalLink,
  FileSpreadsheet,
  FolderOpen,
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
} from 'lucide-react';
import { WorkbenchDrawer } from './WorkbenchDrawer';
import { PayrollReviewSummary } from './PayrollReviewSummary';
import { businessLogEntries } from '../lib/payrollBusinessLogs';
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
  resolvePayrollGeneratedAt,
  type PayrollPostActionRun,
  type PayrollQueueTask,
} from '../lib/payrollQueue';
import { toneClass } from '../lib/statusSemantics';

export type PayrollDetailTab = 'activity' | 'review' | 'refresh-price' | 'exclude-problems';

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

  useEffect(() => {
    setShowAllActivity(false);
    setShowTechnical(false);
    setCopiedTaskId(false);
    setEditingCode(false);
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
  const { business, technical } = businessLogEntries(rawLogs);
  const reviewSummary = task.preparation?.result?.review_summary;
  const priceAction = task.post_actions?.refresh_price;
  const excludeAction = task.post_actions?.exclude_problems;
  const priceRuns: PayrollPostActionRun[] = Array.isArray(priceAction?.runs) ? priceAction.runs : [];
  const excludeRuns: PayrollPostActionRun[] = Array.isArray(excludeAction?.runs) ? excludeAction.runs : [];
  const priceRunCount = priceAction?.run_count ?? priceRuns.length;
  const excludeRunCount = excludeAction?.run_count ?? excludeRuns.length;
  const isPriceBusy = priceRefreshing || priceAction?.status === 'running';
  const isExcludeBusy = problemExcluding || excludeAction?.status === 'running';
  const shortTaskId = task.id ? task.id.slice(0, 6).toUpperCase() : '';
  const trimmedCode = (task.approval_code || '').trim();
  const displayCode = trimmedCode || '待填写审批编号';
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

  return (
    <WorkbenchDrawer
      title={`批次详情 · ${displayCode}`}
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
              <>
                <button
                  type="button"
                  className="wbx-btn wbx-btn--primary wbx-btn--sm"
                  disabled={busy}
                  onClick={() => onDownload(task)}
                >
                  <Download size={13} aria-hidden="true" />
                  <span>下载成品包</span>
                </button>
                <button
                  type="button"
                  className="wbx-btn wbx-btn--sm"
                  disabled={busy}
                  onClick={() => onOpenDirectory(task)}
                >
                  <FolderOpen size={13} aria-hidden="true" />
                  <span>结果目录</span>
                </button>
              </>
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

        {/* 4. 抽屉内审批编号直编栏 + 6 字段结构化业务摘要 */}
        <div className="pq-drawer__approval-bar">
          <span className="pq-drawer__approval-label">审批编号</span>
          {editingCode && !task.legacy ? (
            <div className="pq-drawer__approval-editor">
              <input
                autoFocus
                value={codeDraft}
                maxLength={64}
                placeholder="输入核算审批编号（如 SP-20261121-005）"
                aria-label="编辑批次审批编号"
                onChange={e => setCodeDraft(e.target.value)}
                onKeyDown={e => {
                  if (e.key === 'Enter') void commitCode();
                  else if (e.key === 'Escape') {
                    setCodeDraft(task.approval_code || '');
                    setEditingCode(false);
                  }
                }}
              />
              <button
                type="button"
                className="wbx-btn wbx-btn--primary wbx-btn--sm"
                disabled={savingCode}
                onClick={() => void commitCode()}
              >
                {savingCode ? '保存中…' : '保存'}
              </button>
              <button
                type="button"
                className="wbx-btn wbx-btn--sm wbx-btn--ghost"
                disabled={savingCode}
                onClick={() => {
                  setCodeDraft(task.approval_code || '');
                  setEditingCode(false);
                }}
              >
                <X size={13} aria-hidden="true" />
              </button>
            </div>
          ) : (
            <div className="pq-drawer__approval-display">
              <strong className={`tabular-nums${trimmedCode ? '' : ' is-empty'}`}>{displayCode}</strong>
              {trimmedCode && onCopyApproval && (
                <button
                  type="button"
                  className="wbx-btn wbx-btn--sm wbx-btn--ghost"
                  title="复制审批编号"
                  aria-label="复制审批编号"
                  onClick={() => onCopyApproval(trimmedCode)}
                >
                  <Copy size={12.5} aria-hidden="true" />
                  <span>复制</span>
                </button>
              )}
              {!task.legacy && onSaveApproval && (
                <button
                  type="button"
                  className="wbx-btn wbx-btn--sm wbx-btn--ghost"
                  aria-label={trimmedCode ? '修改审批编号' : '填写审批编号'}
                  onClick={() => {
                    setCodeDraft(task.approval_code || '');
                    setEditingCode(true);
                  }}
                >
                  <Pencil size={12.5} aria-hidden="true" />
                  <span>{trimmedCode ? '修改' : '立即填写'}</span>
                </button>
              )}
              {onNavigateTaskCenter && (
                <button
                  type="button"
                  className="wbx-btn wbx-btn--sm wbx-btn--ghost pq-drawer__approval-link"
                  onClick={() => {
                    onClose();
                    onNavigateTaskCenter();
                  }}
                >
                  <ExternalLink size={12.5} aria-hidden="true" />
                  <span>关联任务中心</span>
                </button>
              )}
            </div>
          )}
        </div>

        <dl className="pq-drawer__facts">
          <div>
            <dt>城市</dt>
            <dd>{task.plan?.city || '待识别'}</dd>
          </div>
          <div>
            <dt>结算周期</dt>
            <dd className="tabular-nums">
              {periodRange || '—'}
            </dd>
          </div>
          <div>
            <dt>核算类型</dt>
            <dd>
              <span className={`pq-type-text is-${typeTone}`}>
                {payrollModeName(task)}
                {task.legacy ? ' · 历史' : ''}
              </span>
            </dd>
          </div>
          <div>
            <dt>匹配模式</dt>
            <dd>
              <span className={`pq-match-pill${task.match_mode === 'id_only' ? ' is-id-only' : ''}`}>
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
            <dd className="tabular-nums flex items-center gap-1.5">
              <span className="font-mono font-medium text-[var(--wbx-text)]" title={shortTaskId || ''}>
                {shortTaskId || '—'}
              </span>
              {shortTaskId && (
                <button
                  type="button"
                  className="inline-flex items-center gap-0.5 rounded px-1.5 py-0.5 text-[11px] text-[var(--wbx-text-muted)] hover:bg-[var(--wbx-surface-hover)] hover:text-[var(--wbx-text)] transition-colors"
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
                  {copiedTaskId ? <Check size={11} className="text-[var(--wbx-success)]" /> : <Copy size={11} />}
                  <span>{copiedTaskId ? '已复制' : '复制'}</span>
                </button>
              )}
            </dd>
          </div>
          <div className="pq-drawer__fact-wide">
            <dt>申请模板</dt>
            <dd className="pq-drawer__template" title={task.template_name}>
              <FileSpreadsheet size={13} aria-hidden="true" />
              <span>{task.template_name || '—'}</span>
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
            aria-selected={activeTab === 'refresh-price'}
            className={`pq-drawer__tab${activeTab === 'refresh-price' ? ' is-active' : ''}`}
            onClick={() => setActiveTab('refresh-price')}
          >
            <RefreshCw size={13} className={isPriceBusy ? 'animate-spin' : ''} aria-hidden="true" />
            <span>价格重刷</span>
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
              <div className="tc-drawer__section-head">
                <span className="tc-drawer__section-title">
                  执行时间线与节点追踪（{business.length} 条）
                </span>
                {technical.length > 0 && (
                  <button
                    type="button"
                    className="wbx-btn wbx-btn--sm wbx-btn--ghost"
                    onClick={() => setShowTechnical(prev => !prev)}
                  >
                    {showTechnical ? '隐藏诊断' : `诊断（${technical.length}）`}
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
                <p className="tc-drawer__empty">任务启动后，此处将实时记录资料拉取、扣款匹配与核算节点。</p>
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

          {(activeTab === 'refresh-price' || activeTab === 'exclude-problems') && (() => {
            const isPrice = activeTab === 'refresh-price';
            const runs = isPrice ? priceRuns : excludeRuns;
            const isRunningNow = isPrice ? isPriceBusy : isExcludeBusy;
            const localErr = isPrice ? localPriceError : localExcludeError;
            const label = isPrice ? '价格重刷' : '问题单剔除';
            return (
              <div className="pq-drawer__section">
                {isRunningNow && (
                  <div className="pq-drawer__live-banner" role="status" aria-live="polite">
                    <span className="pq-drawer__live-dot" aria-hidden="true" />
                    <span>
                      {isPrice
                        ? '正在自动拉取新蓝橙最新价格档案并重刷工资表，日志将实时同步至此…'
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
                      const runLogs = Array.isArray(run.logs) ? run.logs : [];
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
                          {run.message && (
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
                            <p className="tc-drawer__empty">暂无详细节点日志。</p>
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
                <span>下载成品包</span>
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
