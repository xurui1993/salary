import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  ArchiveRestore,
  Check,
  ChevronDown,
  ChevronRight,
  ChevronUp,
  Download,
  FileSpreadsheet,
  FolderOpen,
  Loader2,
  Pencil,
  RefreshCw,
  Scissors,
  Search,
  ShieldAlert,
  Square,
  Trash2,
  UploadCloud,
  X,
} from 'lucide-react';
import type { CorePageProps } from './CorePage';
import { ControlPanel } from './ControlPanel';
import { PayrollBatchDetailDrawer, type MaterialFileEntry, type PayrollDetailTab } from './PayrollBatchDetailDrawer';
import { WorkbenchDrawer } from './WorkbenchDrawer';
import { StatusHoverPopover } from './StatusHoverPopover';
import { SkeletonRows } from './SkeletonRows';
import { WorkbenchConfirmModal, WorkbenchToast, type ToastNotice } from './WorkbenchFeedback';
import { toneClass } from '../lib/statusSemantics';
import { SystemTemplatesPanel } from './SystemTemplatesPanel';
import { readDownloadResponse, saveDownloadBlob } from '../lib/outputDownload';
import { businessLogEntries } from '../lib/payrollBusinessLogs';
import {
  buildPayrollQueueFingerprint,
  computeAdaptivePollDelay,
  hasActivePayrollQueueTasks,
} from '../lib/perfUtils';
import {
  buildPayrollProgressPopoverData,
  buildPostActionPopoverData,
  canPermanentlyDeletePayrollTask,
  copyTextToClipboard,
  detectDuplicateUploadNames,
  formatPayrollDateTime,
  legacyPayrollTask,
  normalizePayrollMatchMode,
  normalizePayrollMatchModePreference,
  payrollCycleLabel,
  payrollElapsed,
  payrollMatchModeLabel,
  payrollModeName,
  payrollPeriodRange,
  payrollQueueRunning,
  payrollQueueStatus,
  payrollTypeTone,
  resolveDownloadFilename,
  resolvePayrollApprovalCode,
  resolvePayrollElapsedText,
  resolvePayrollGeneratedAt,
  sortPayrollTasks,
  summarizePayrollTasks,
  type PayrollPostActionState,
  type PayrollQueueTask,
  type PayrollSortKey,
} from '../lib/payrollQueue';
import { paginateEntries } from '../lib/deductionCategories';
import {
  filterPayrollQueueAdvanced,
  filterPayrollQueueTasks,
  type PayrollQueueFilterTab,
} from '../lib/workbenchFilters';
import { usePlatformAuthSnapshot } from '../lib/demoMode';

type Props = Pick<
  CorePageProps,
  | 'config'
  | 'onConfigChange'
  | 'progress'
  | 'progressText'
  | 'logs'
  | 'payrollPreparation'
  | 'apiFetch'
  | 'onPreparationChange'
  | 'onUploadFiles'
  | 'onRun'
  | 'onOpenConnections'
  | 'onOpenFengshenLogin'
  | 'onOpenDeductions'
  | 'onOpenSettings'
  | 'onNavigateTaskCenter'
  | 'uploadExtracted'
  | 'active'
> & { isRunning: boolean };

const API = '/api/parttime/queue';

function taskLabel(task: PayrollQueueTask) {
  return (task.approval_code || '').trim() || '未填写审批编号的任务';
}

function ApprovalCell({
  task,
}: {
  task: PayrollQueueTask;
  onSave?: (task: PayrollQueueTask, code: string) => Promise<void>;
}) {
  const code = resolvePayrollApprovalCode(task);
  return (
    <span
      className={`pq-code-text${code ? ' tabular-nums' : ' is-empty'}`}
      title={code ? `自动识别自模板文件名：${task.template_name || code}` : '模板文件名未包含括号审批编号'}
    >
      {code || '—'}
    </span>
  );
}

export type PostActionLocalState = {
  status: 'running' | 'success' | 'error';
  message?: string;
  createdAt?: string;
  attachmentName?: string;
};

export type PriceRefreshState = PostActionLocalState;

function mergePostActionSlot(
  serverSlot: PayrollPostActionState | undefined,
  localState: PostActionLocalState | undefined,
): PayrollPostActionState | null {
  if (!serverSlot && !localState) return null;
  if (localState?.status === 'running') {
    return {
      ...(serverSlot || {}),
      status: 'running',
      progress: serverSlot?.status === 'running' ? serverSlot.progress : 8,
      created_at: serverSlot?.status === 'running' ? serverSlot.created_at : (localState.createdAt || serverSlot?.created_at),
      attachment_name: localState.attachmentName || serverSlot?.attachment_name,
      current_action: serverSlot?.status === 'running' ? serverSlot.current_action : undefined,
    };
  }
  if (serverSlot) return serverSlot;
  if (localState) {
    return {
      status: localState.status === 'success' ? 'completed' : 'error',
      message: localState.message,
      created_at: localState.createdAt,
      attachment_name: localState.attachmentName,
    };
  }
  return null;
}

export function PayrollQueueTable({
  tasks,
  selectedId,
  activeDetailId,
  checked,
  onSelect,
  onOpenDetail,
  onCheck,
  onCheckAll,
  onStop,
  onRemove,
  onPermanentDelete,
  onDownload,
  onOpenDirectory,
  onRefreshPrice,
  onExcludeProblems,
  priceRefreshStates,
  problemExcludeStates,
  onRestore,
  onApproval,
  busy = false,
  hidden = false,
  emptyState,
}: {
  tasks: PayrollQueueTask[];
  selectedId?: string;
  activeDetailId?: string;
  expandedId?: string;
  checked: string[];
  onSelect: (id: string) => void;
  onOpenDetail?: (id: string, tab?: PayrollDetailTab) => void;
  onToggleExpand?: (id: string) => void;
  onCheck: (id: string) => void;
  onCheckAll: () => void;
  onStop: (task: PayrollQueueTask) => void;
  onRemove: (tasks: PayrollQueueTask[]) => void;
  onPermanentDelete?: (tasks: PayrollQueueTask[]) => void;
  onDownload: (task: PayrollQueueTask) => void;
  onOpenDirectory?: (task: PayrollQueueTask) => void;
  onRefreshPrice?: (task: PayrollQueueTask) => void;
  onExcludeProblems?: (task: PayrollQueueTask) => void;
  priceRefreshStates?: Record<string, PostActionLocalState>;
  problemExcludeStates?: Record<string, PostActionLocalState>;
  onRestore: (tasks: PayrollQueueTask[]) => void;
  onApproval: (task: PayrollQueueTask, code: string) => Promise<void>;
  renderDetail?: (task: PayrollQueueTask) => React.ReactNode;
  busy?: boolean;
  hidden?: boolean;
  emptyState?: React.ReactNode;
}) {
  const allChecked = tasks.length > 0 && tasks.every(task => checked.includes(task.id));
  return (
    <div className="pq-table-scroll wbx-table-scroll wbx-payroll__scroll">
      <table className="pq-table wbx-table wbx-payroll__table">
        <thead>
          <tr>
            <th className="pq-check">
              <input
                type="checkbox"
                aria-label="选择全部任务"
                checked={allChecked}
                disabled={!tasks.length || busy}
                onChange={onCheckAll}
              />
            </th>
            <th className="pq-col-approval">审批编号</th>
            <th className="pq-col-match">核算模式</th>
            <th className="pq-col-city">城市</th>
            <th className="pq-col-period">周期</th>
            <th className="pq-col-type">类型</th>
            <th className="pq-col-applicants">人数</th>
            <th className="pq-col-generated">生成时间</th>
            <th className="pq-col-progress">核算进度</th>
            <th className="pq-col-ops">操作</th>
          </tr>
        </thead>
        <tbody>
          {tasks.map(task => {
            const state = payrollQueueStatus(task.status);
            const running = payrollQueueRunning(task);
            const done = task.status === 'completed';
            const isWaiting = task.status === 'waiting_confirmation' || task.status === 'waiting_materials';
            const isError = task.status === 'error' || task.status === 'interrupted';
            const isDetailOpen = activeDetailId === task.id;
            const errorHint =
              task.status === 'error' && !task.current_action
                ? businessLogEntries(task.logs?.length ? task.logs : task.preparation?.execution_logs)
                    .business.filter(entry => /ERROR|WARN/.test(entry.level || ''))
                    .pop()?.text || ''
                : '';
            const authWait = task.auth_wait as { source?: string; since?: number; verification?: boolean } | null | undefined;
            const waitMinutes = authWait?.since ? Math.max(0, Math.floor((Date.now() / 1000 - Number(authWait.since)) / 60)) : 0;
            const waitText = authWait
              ? `等待${String(authWait.source || '平台').trim()}登录${waitMinutes ? ` · 已等待 ${waitMinutes} 分钟` : ''}`
              : '';
            const progressDesc = waitText || task.current_action || errorHint;
            const cycleLabel = payrollCycleLabel(task.plan);
            const periodRange = payrollPeriodRange(task.plan);
            const typeTone = payrollTypeTone(task.mode);
            const generatedAt = resolvePayrollGeneratedAt(task);
            const generatedTimeText = generatedAt ? formatPayrollDateTime(generatedAt) : null;
            const canDelete = canPermanentlyDeletePayrollTask(task);
            const pct = Number.isFinite(task.progress) ? Math.max(0, Math.min(100, Math.round(task.progress))) : 0;
            const showProgressBar = running && task.status !== 'queued' && pct > 0;
            const popoverModel = buildPayrollProgressPopoverData(task, {
              fallbackAction: progressDesc,
            });

            return (
              <tr
                key={task.id}
                className={`pq-row${task.id === selectedId ? ' is-selected' : ''}${isDetailOpen ? ' is-detail-open' : ''}`}
                onClick={() => {
                  onSelect(task.id);
                  onOpenDetail?.(task.id);
                }}
              >
                <td className="pq-check">
                  <input
                    type="checkbox"
                    aria-label={`选择任务 ${taskLabel(task)}`}
                    checked={checked.includes(task.id)}
                    disabled={busy}
                    onClick={event => event.stopPropagation()}
                    onChange={() => onCheck(task.id)}
                  />
                </td>
                <td className="pq-col-approval">
                  <ApprovalCell task={task} onSave={onApproval} />
                </td>
                <td className="pq-col-match">
                  <span
                    className={`pq-fact-chip${
                      normalizePayrollMatchMode(task.match_mode) === 'id_only'
                        ? ' is-id-only'
                        : normalizePayrollMatchMode(task.match_mode) === 'cross_station'
                          ? ' is-cross-station'
                          : ''
                    }`}
                  >
                    {payrollMatchModeLabel(task.match_mode)}
                  </span>
                </td>
                <td className="pq-col-city">
                  <span className={`pq-city-text${task.plan?.city ? '' : ' is-muted'}`}>
                    {task.plan?.city || (task.status === 'queued' ? '待识别' : '识别中')}
                  </span>
                </td>
                <td className="pq-col-period">
                  <span className="pq-period-inline tabular-nums">
                    {periodRange || (task.plan ? '—' : '按上传顺序')}
                  </span>
                </td>
                <td className="pq-col-type">
                  <span className={`pq-type-text is-${typeTone}`}>{payrollModeName(task)}</span>
                  {task.legacy && <small className="pq-type-legacy">历史</small>}
                </td>
                <td className="pq-col-applicants tabular-nums">
                  {task.plan?.applicants != null ? (
                    <span className="pq-num-text">{task.plan.applicants}</span>
                  ) : (
                    <span className="pq-empty-val">—</span>
                  )}
                </td>
                <td className="pq-col-generated tabular-nums">
                  {generatedTimeText ? (
                    <span className="pq-generated-text" title={generatedTimeText}>
                      {generatedTimeText}
                    </span>
                  ) : (
                    <span className="pq-empty-val">—</span>
                  )}
                </td>
                <td className="pq-col-progress">
                  <div className="pq-progress-top">
                    <StatusHoverPopover model={popoverModel}>
                      <span
                        className={`wbx-pill ${toneClass(state.tone)}${showProgressBar ? ' wbx-pill--has-progress' : ''}`}
                        aria-label={showProgressBar ? `${state.label} ${pct}%` : state.label}
                      >
                        {showProgressBar && (
                          <span
                            className="wbx-pill__fill"
                            style={{ width: `${pct}%` }}
                            aria-hidden="true"
                          />
                        )}
                        <span className="wbx-pill__content">
                          <span className="wbx-pill__lead">
                            {running && task.status !== 'stopping' && task.status !== 'queued' ? (
                              <Loader2 size={11.5} className="animate-spin wbx-pill__icon" aria-hidden="true" />
                            ) : (
                              <span className="wbx-pill__dot" aria-hidden="true" />
                            )}
                            <span className="wbx-pill__label">{state.label}</span>
                          </span>
                          {showProgressBar && (
                            <span className="wbx-pill__pct tabular-nums">{pct}%</span>
                          )}
                        </span>
                      </span>
                    </StatusHoverPopover>
                    {waitText && (
                      <small className="pq-auth-wait" role="status">{waitText}</small>
                    )}
                  </div>
                </td>
                {/* 4 轨定宽操作网格：[26px 辅助图标] [74px 主操作] [9px 分割线] [26px 移出] */}
                <td className="pq-col-ops">
                  <div
                    className={`pq-row-actions${hidden ? ' is-archived' : ''}`}
                    onClick={event => event.stopPropagation()}
                  >
                    {hidden ? (
                      <>
                        <button
                          type="button"
                          className="pq-op-cta is-primary pq-op-slot-main"
                          disabled={busy}
                          onClick={() => onRestore([task])}
                        >
                          <span>恢复</span>
                        </button>
                        {onPermanentDelete && (
                          <>
                            <span className="pq-op-sep pq-op-slot-sep" aria-hidden="true" />
                            <button
                              type="button"
                              className="pq-icon-btn pq-delete-btn pq-op-slot-remove"
                              title={canDelete ? '彻底删除' : '执行中任务请先停止后再彻底删除'}
                              aria-label={`彻底删除 ${taskLabel(task)}`}
                              disabled={busy || !canDelete}
                              onClick={() => onPermanentDelete([task])}
                            >
                              <Trash2 size={13.5} aria-hidden="true" />
                            </button>
                          </>
                        )}
                      </>
                    ) : (
                      <>
                        {done && task.batch_id && (() => {
                          const refreshLocal = priceRefreshStates?.[task.id];
                          const excludeLocal = problemExcludeStates?.[task.id];
                          const refreshSlot = mergePostActionSlot(task.post_actions?.refresh_price, refreshLocal);
                          const excludeSlot = mergePostActionSlot(task.post_actions?.exclude_problems, excludeLocal);

                          const isRefreshingPrice = refreshSlot?.status === 'running';
                          const isRefreshDone = refreshLocal?.status === 'success' || (!refreshLocal && refreshSlot?.status === 'completed');
                          const isRefreshError = refreshLocal?.status === 'error' || (!refreshLocal && refreshSlot?.status === 'error');
                          const refreshPct =
                            typeof refreshSlot?.progress === 'number' && Number.isFinite(refreshSlot.progress)
                              ? Math.max(0, Math.min(100, Math.round(refreshSlot.progress)))
                              : 0;
                          const showRefreshFill = isRefreshingPrice && refreshPct > 0;

                          const isExcludingProblems = excludeSlot?.status === 'running';
                          const isExcludeDone = excludeLocal?.status === 'success' || (!excludeLocal && excludeSlot?.status === 'completed');
                          const isExcludeError = excludeLocal?.status === 'error' || (!excludeLocal && excludeSlot?.status === 'error');
                          const excludePct =
                            typeof excludeSlot?.progress === 'number' && Number.isFinite(excludeSlot.progress)
                              ? Math.max(0, Math.min(100, Math.round(excludeSlot.progress)))
                              : 0;
                          const showExcludeFill = isExcludingProblems && excludePct > 0;

                          const anyPostRunning = isRefreshingPrice || isExcludingProblems;

                          const refreshBtnClass = [
                            'pq-op-mini-btn',
                            isRefreshingPrice
                              ? 'is-refreshing'
                              : isRefreshDone
                                ? 'is-refresh-done'
                                : isRefreshError
                                  ? 'is-refresh-error'
                                  : '',
                            showRefreshFill ? 'pq-op-mini-btn--has-progress' : '',
                          ]
                            .filter(Boolean)
                            .join(' ');

                          const excludeBtnClass = [
                            'pq-op-mini-btn',
                            isExcludingProblems
                              ? 'is-refreshing'
                              : isExcludeDone
                                ? 'is-refresh-done'
                                : isExcludeError
                                  ? 'is-refresh-error'
                                  : '',
                            showExcludeFill ? 'pq-op-mini-btn--has-progress' : '',
                          ]
                            .filter(Boolean)
                            .join(' ');

                          const refreshPopover = buildPostActionPopoverData('refresh_price', refreshSlot);
                          const excludePopover = buildPostActionPopoverData('exclude_problems', excludeSlot);

                          return (
                            <>
                              <div className="pq-op-aux-group pq-op-slot-aux">
                                <StatusHoverPopover model={refreshPopover}>
                                  <button
                                    type="button"
                                    className={refreshBtnClass}
                                    aria-label={`兼职价格重刷 ${taskLabel(task)}`}
                                    aria-busy={isRefreshingPrice}
                                    disabled={busy || anyPostRunning}
                                    onClick={() => onRefreshPrice?.(task)}
                                  >
                                    {showRefreshFill && (
                                      <span
                                        className="pq-op-mini-btn__fill"
                                        style={{ width: `${refreshPct}%` }}
                                        aria-hidden="true"
                                      />
                                    )}
                                    <span className="pq-op-mini-btn__content">
                                      {isRefreshingPrice ? (
                                        <RefreshCw size={11.5} className="pq-spin" aria-hidden="true" />
                                      ) : isRefreshDone ? (
                                        <Check size={11.5} aria-hidden="true" />
                                      ) : isRefreshError ? (
                                        <AlertTriangle size={11.5} aria-hidden="true" />
                                      ) : (
                                        <RefreshCw size={11.5} aria-hidden="true" />
                                      )}
                                      <span className="tabular-nums">
                                        {isRefreshingPrice
                                          ? refreshPct > 0
                                            ? `重刷 ${refreshPct}%`
                                            : '重刷中…'
                                          : isRefreshError
                                            ? '重刷失败'
                                            : '数据重刷'}
                                      </span>
                                    </span>
                                  </button>
                                </StatusHoverPopover>
                                <StatusHoverPopover model={excludePopover}>
                                  <button
                                    type="button"
                                    className={excludeBtnClass}
                                    aria-label={`问题单剔除 ${taskLabel(task)}`}
                                    aria-busy={isExcludingProblems}
                                    disabled={busy || anyPostRunning}
                                    onClick={() => onExcludeProblems?.(task)}
                                  >
                                    {showExcludeFill && (
                                      <span
                                        className="pq-op-mini-btn__fill"
                                        style={{ width: `${excludePct}%` }}
                                        aria-hidden="true"
                                      />
                                    )}
                                    <span className="pq-op-mini-btn__content">
                                      {isExcludingProblems ? (
                                        <Loader2 size={11.5} className="pq-spin" aria-hidden="true" />
                                      ) : isExcludeDone ? (
                                        <Check size={11.5} aria-hidden="true" />
                                      ) : isExcludeError ? (
                                        <AlertTriangle size={11.5} aria-hidden="true" />
                                      ) : (
                                        <Scissors size={11.5} aria-hidden="true" />
                                      )}
                                      <span className="tabular-nums">
                                        {isExcludingProblems
                                          ? excludePct > 0
                                            ? `剔除 ${excludePct}%`
                                            : '剔除中…'
                                          : isExcludeError
                                            ? '剔除失败'
                                            : '问题单剔除'}
                                      </span>
                                    </span>
                                  </button>
                                </StatusHoverPopover>
                                <button
                                  type="button"
                                  className="pq-icon-btn"
                                  title="打开本地结果目录"
                                  aria-label={`打开 ${taskLabel(task)} 结果目录`}
                                  disabled={busy}
                                  onClick={() => onOpenDirectory?.(task)}
                                >
                                  <FolderOpen size={13.5} aria-hidden="true" />
                                </button>
                              </div>
                              <button
                                type="button"
                                className="pq-op-cta is-primary pq-op-slot-main"
                                title="下载核算成品"
                                aria-label={`下载 ${taskLabel(task)} 核算成品`}
                                disabled={busy || anyPostRunning}
                                onClick={() => onDownload(task)}
                              >
                                <span>下载</span>
                              </button>
                            </>
                          );
                        })()}
                        {isWaiting && (
                          <button
                            type="button"
                            className="pq-op-cta is-warn pq-op-slot-main"
                            onClick={() => {
                              onSelect(task.id);
                              onOpenDetail?.(task.id, 'activity');
                            }}
                          >
                            <span>{task.status === 'waiting_confirmation' ? '确认扣款' : '去处理'}</span>
                          </button>
                        )}
                        {isError && (
                          <button
                            type="button"
                            className="pq-op-cta is-danger pq-op-slot-main"
                            onClick={() => {
                              onSelect(task.id);
                              onOpenDetail?.(task.id, 'activity');
                            }}
                          >
                            <span>查看原因</span>
                          </button>
                        )}
                        {running && (
                          <button
                            type="button"
                            className="pq-stop-btn pq-op-slot-main"
                            title={
                              task.status === 'stopping'
                                ? '停止中'
                                : task.status === 'queued'
                                  ? '取消排队'
                                  : '停止任务'
                            }
                            aria-label={`${task.status === 'queued' ? '取消排队' : '停止'} ${taskLabel(task)}`}
                            disabled={busy || task.status === 'stopping'}
                            onClick={() => onStop(task)}
                          >
                            {task.status === 'stopping' ? '停止中' : task.status === 'queued' ? '取消' : '停止'}
                          </button>
                        )}
                        {((done && task.batch_id) || isWaiting || isError || running) && (
                          <span className="pq-op-sep pq-op-slot-sep" aria-hidden="true" />
                        )}
                        <button
                          type="button"
                          className="pq-icon-btn pq-remove-btn pq-op-slot-remove"
                          title={running ? '停止并移出' : '移出任务'}
                          aria-label={`${running ? '停止并移出' : '移出'} ${taskLabel(task)}`}
                          disabled={busy || task.status === 'stopping'}
                          onClick={() => onRemove([task])}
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
      {!tasks.length && (emptyState ?? (
        <div className="pq-empty">
          <FileSpreadsheet size={28} />
          <strong>{hidden ? '没有已移出的任务' : '还没有核算任务'}</strong>
          <p>{hidden ? '移出只隐藏记录，原文件始终保留。' : '上传多个模板后，每份模板会建立一个独立任务。'}</p>
        </div>
      ))}
    </div>
  );
}

export function PayrollTaskActivity({ logs }: { logs: PayrollQueueTask['logs'] }) {
  const { business, technical } = businessLogEntries(logs || []);
  const recent = business.slice(-5);
  return (
    <div className="pq-activity">
      <h4>任务动态</h4>
      {recent.length ? (
        <ol className="pq-log-list">{recent.map((entry, index) => logLine(entry, index))}</ol>
      ) : (
        <p className="wbx-hint">任务开始后在这里显示关键进展。</p>
      )}
      {business.length > 5 && (
        <details className="pq-disclosure">
          <summary>全部业务记录（{business.length}）</summary>
          <ol className="pq-log-list pq-log-history">{business.map((entry, index) => logLine(entry, index))}</ol>
        </details>
      )}
      {!!technical.length && (
        <details className="pq-disclosure pq-technical">
          <summary>详细诊断（{technical.length}）</summary>
          <pre>{technical.map(entry => entry.text).join('\n')}</pre>
        </details>
      )}
    </div>
  );
}

function logLine(entry: { time?: string; text: string; level?: string }, index: number) {
  return (
    <li key={index} className={/ERROR|WARN/.test(entry.level || '') ? 'is-attention' : ''}>
      {entry.time && <time>{formatLogTime(entry.time)}</time>}
      <span>{entry.text}</span>
    </li>
  );
}

function formatLogTime(value: string) {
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
  return value.match(/(?:T|\s)(\d{2}:\d{2}(?::\d{2})?)/)?.[1] || value;
}

export function FlashPayrollWorkbench({
  config,
  onConfigChange,
  progress,
  progressText,
  logs,
  payrollPreparation: value,
  apiFetch,
  onPreparationChange,
  onUploadFiles,
  onOpenConnections,
  onOpenFengshenLogin,
  onOpenDeductions,
  onNavigateTaskCenter,
  active = true,
}: Props) {
  const [tasks, setTasks] = useState<PayrollQueueTask[]>([]);
  const [selectedId, setSelectedId] = useState('');
  const [checked, setChecked] = useState<string[]>([]);
  const [detailTaskId, setDetailTaskId] = useState('');
  const [dataRefreshDialogTask, setDataRefreshDialogTask] = useState<PayrollQueueTask | null>(null);
  const [refreshTargetPrice, setRefreshTargetPrice] = useState(true);
  const [refreshTargetBinding, setRefreshTargetBinding] = useState(true);
  const [detailTab, setDetailTab] = useState<PayrollDetailTab | undefined>(undefined);
  const [priceRefreshStates, setPriceRefreshStates] = useState<Record<string, PostActionLocalState>>({});
  const [problemExcludeStates, setProblemExcludeStates] = useState<Record<string, PostActionLocalState>>({});
  const priceRefreshTimersRef = useRef<Record<string, ReturnType<typeof setTimeout>>>({});
  const problemExcludeTimersRef = useRef<Record<string, ReturnType<typeof setTimeout>>>({});
  const excludeFileInputRef = useRef<HTMLInputElement>(null);
  const pendingExcludeTaskRef = useRef<PayrollQueueTask | null>(null);
  const [loading, setLoading] = useState(true);
  const [uploading, setUploading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [loadError, setLoadError] = useState('');
  const [toast, setToast] = useState<ToastNotice | null>(null);
  const [templates, setTemplates] = useState(false);
  const [hidden, setHidden] = useState(false);
  const [removeTargets, setRemoveTargets] = useState<PayrollQueueTask[]>([]);
  const [deleteTargets, setDeleteTargets] = useState<PayrollQueueTask[]>([]);
  const [deleteFiles, setDeleteFiles] = useState(true);
  const [skipLegacy, setSkipLegacy] = useState(false);
  const [intakeCollapsed, setIntakeCollapsed] = useState(false);

  // 多维筛选与排序状态
  const [queueFilterTab, setQueueFilterTab] = useState<PayrollQueueFilterTab>('all');
  const [queueSearch, setQueueSearch] = useState('');
  const [cityFilter, setCityFilter] = useState('');
  const [modeFilter, setModeFilter] = useState('');
  const [missingApprovalOnly, setMissingApprovalOnly] = useState(false);
  const [alertOnly, setAlertOnly] = useState(false);
  const [sortKey, setSortKey] = useState<PayrollSortKey>('generated_desc');
  const [queuePage, setQueuePage] = useState(1);
  const [queuePageSize, setQueuePageSize] = useState(20);
  const auth = usePlatformAuthSnapshot();

  const api = useRef(apiFetch);
  api.current = apiFetch;
  const selectedRef = useRef(selectedId);
  selectedRef.current = selectedId;
  const detailTaskIdRef = useRef(detailTaskId);
  detailTaskIdRef.current = detailTaskId;
  const guard = useRef(false);
  const fetching = useRef(false);
  const readController = useRef<AbortController | null>(null);
  const mounted = useRef(true);
  const focusBatchRef = useRef('');
  const excludeSeparation = config.payrollExcludeSeparation ?? true;
  const skipPaymentBinding = Boolean(config.payrollSkipPaymentBinding);
  const forceRefreshBinding = Boolean(config.payrollForceRefreshBinding);
  const enableInterceptor = Boolean(config.enableInterceptor);
  const matchMode = normalizePayrollMatchModePreference(config.payrollMatchMode);

  const pushToast = useCallback((text: string, tone: ToastNotice['tone'] = 'success') => {
    setToast({ id: Date.now() + Math.random(), tone, text });
  }, []);

  const request = useCallback(async (url: string, body?: unknown) => {
    const response = await api.current(
      url,
      body === undefined
        ? { cache: 'no-store', signal: AbortSignal.timeout(120000) }
        : {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
            signal: AbortSignal.timeout(120000),
          },
    );
    if (!response.ok) {
      const result = await response.json().catch(() => ({}));
      throw Error(
        typeof result.detail === 'string'
          ? result.detail
          : typeof result.error === 'string'
            ? result.error
            : `操作未完成（${response.status}），请检查连接后再操作。`,
      );
    }
    return response;
  }, []);

  const refreshSeq = useRef(0);
  const tasksFingerprintRef = useRef('');
  const hasActiveTasksRef = useRef(false);
  const refresh = useCallback(
    async (force = false) => {
      if (fetching.current && !force) return null;
      if (fetching.current && force) {
        const deadline = Date.now() + 4000;
        while (fetching.current && Date.now() < deadline) {
          await new Promise(resolve => setTimeout(resolve, 50));
        }
      }
      fetching.current = true;
      const seq = ++refreshSeq.current;
      const controller = new AbortController();
      readController.current = controller;
      try {
        const parameters = new URLSearchParams();
        if (hidden) parameters.set('hidden', 'true');
        const activeLogId = detailTaskIdRef.current || selectedRef.current;
        if (activeLogId) parameters.set('detail_id', activeLogId);
        const response = await api.current(API + (parameters.size ? '?' + parameters.toString() : ''), {
          cache: 'no-store',
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]),
        });
        const result = await response.json();
        if (!response.ok || !Array.isArray(result.tasks)) {
          throw Error(typeof result.detail === 'string' ? result.detail : '任务队列暂时无法更新');
        }
        if (mounted.current && !controller.signal.aborted && seq === refreshSeq.current) {
          const incomingTasks = result.tasks as PayrollQueueTask[];
          hasActiveTasksRef.current = hasActivePayrollQueueTasks(incomingTasks);
          const nextFp = `${detailTaskIdRef.current || selectedRef.current || ''}#${buildPayrollQueueFingerprint(incomingTasks)}`;
          if (force || nextFp !== tasksFingerprintRef.current) {
            tasksFingerprintRef.current = nextFp;
            setTasks(incomingTasks);
          }
          setLoadError(prev => (prev ? '' : prev));
        }
        return result.tasks as PayrollQueueTask[];
      } catch (e) {
        if (mounted.current && !controller.signal.aborted && seq === refreshSeq.current) {
          setLoadError(e instanceof Error ? e.message : '任务队列暂时无法更新');
        }
        return null;
      } finally {
        if (seq === refreshSeq.current) fetching.current = false;
        if (mounted.current && seq === refreshSeq.current) setLoading(prev => (prev ? false : prev));
      }
    },
    [hidden],
  );

  useEffect(() => {
    mounted.current = true;
    if (!active) {
      return () => {
        readController.current?.abort();
      };
    }
    let disposed = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const schedule = () => {
      if (disposed) return;
      const delay = computeAdaptivePollDelay({
        hasActiveTasks: hasActiveTasksRef.current,
        isDocumentVisible: document.visibilityState === 'visible',
        isViewActive: true,
        activeMs: 1500,
        idleMs: 8000,
      });
      if (delay !== null) {
        timer = setTimeout(async () => {
          await refresh();
          schedule();
        }, delay);
      }
    };
    const onVisibility = () => {
      clearTimeout(timer);
      if (document.visibilityState === 'visible') {
        void refresh().finally(schedule);
      }
    };
    void refresh().finally(schedule);
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      disposed = true;
      mounted.current = false;
      clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisibility);
      readController.current?.abort();
    };
  }, [refresh, active]);

  useEffect(() => {
    if (active) void refresh();
  }, [selectedId, detailTaskId, refresh, active]);

  useEffect(() => {
    const changed = (event: Event) => {
      const detail = (event as CustomEvent<{ tasks?: PayrollQueueTask[]; autoOpenTaskId?: string }>).detail;
      const incoming = Array.isArray(detail?.tasks) ? detail.tasks : [];
      if (incoming.length) {
        setTasks(previous => {
          const merged = new Map(previous.map(task => [task.id, task]));
          for (const task of incoming) merged.set(task.id, task);
          return Array.from(merged.values());
        });
        setLoading(false);
        const autoOpenId = detail?.autoOpenTaskId;
        if (autoOpenId) {
          setSelectedId(autoOpenId);
          setDetailTab('activity');
          setDetailTaskId(autoOpenId);
        } else {
          setSelectedId(previous => previous || incoming[0].id);
        }
        pushToast(`已提交 ${incoming.length} 个核算任务，正在同步队列…`, 'info');
      }
      void refresh(true);
    };
    window.addEventListener('payroll-queue:changed', changed);
    return () => window.removeEventListener('payroll-queue:changed', changed);
  }, [refresh, pushToast]);

  useEffect(() => {
    setChecked([]);
    setSelectedId('');
    setDetailTaskId('');
    setTasks([]);
    setLoading(true);
  }, [hidden]);

  useEffect(() => {
    const apply = (id: string) => {
      if (!id) return;
      focusBatchRef.current = id;
      try {
        sessionStorage.removeItem('payroll_queue_focus_id');
      } catch {}
      setHidden(false);
      setQueueFilterTab('all');
      setQueueSearch('');
      setCityFilter('');
      setModeFilter('');
      setMissingApprovalOnly(false);
      setAlertOnly(false);
      setQueuePage(1);
      setSelectedId(id);
      void refresh(true);
    };
    let pending = '';
    try {
      pending = sessionStorage.getItem('payroll_queue_focus_id') || '';
    } catch {}
    if (pending) apply(pending);
    const listener = (event: Event) => {
      apply(String((event as CustomEvent<{ id?: string }>).detail?.id || ''));
    };
    window.addEventListener('payroll-queue:focus', listener);
    return () => window.removeEventListener('payroll-queue:focus', listener);
  }, [refresh]);

  

  useEffect(() => {
    setSkipLegacy(false);
  }, [value?.id]);

  // 真实登录后立即清空本地示例焦点并切回后台实时队列
  const prevLoggedInRef = useRef(auth.anyLoggedIn);
  useEffect(() => {
    if (auth.anyLoggedIn && !prevLoggedInRef.current) {
      setChecked([]);
      setSelectedId('');
      setDetailTaskId('');
      setRemoveTargets([]);
      setDeleteTargets([]);
      setQueuePage(1);
      void refresh(true);
    }
    prevLoggedInRef.current = auth.anyLoggedIn;
  }, [auth.anyLoggedIn, refresh]);

  const legacy =
    value && !hidden && !skipLegacy && !tasks.some(task => task.batch_id === value.id)
      ? legacyPayrollTask(value, logs, progress, progressText)
      : null;
  const visible = legacy ? [legacy, ...tasks] : tasks;

  const availableCities = useMemo(() => {
    const set = new Set<string>();
    for (const t of visible) {
      if (t.plan?.city) set.add(t.plan.city);
    }
    return Array.from(set).sort((a, b) => a.localeCompare(b, 'zh-CN'));
  }, [visible]);

  const filteredVisible = useMemo(() => {
    const filtered = filterPayrollQueueAdvanced(visible, {
      tab: queueFilterTab,
      keyword: queueSearch,
      city: cityFilter,
      mode: modeFilter,
      missingApprovalOnly,
      alertOnly,
    });
    return sortPayrollTasks(filtered, sortKey);
  }, [visible, queueFilterTab, queueSearch, cityFilter, modeFilter, missingApprovalOnly, alertOnly, sortKey]);

  const summary = useMemo(() => summarizePayrollTasks(filteredVisible), [filteredVisible]);
  const pagedQueue = useMemo(
    () => paginateEntries(filteredVisible, queuePage, queuePageSize),
    [filteredVisible, queuePage, queuePageSize],
  );
  const pagedTasks = pagedQueue.items;

  const tabCounts = useMemo(
    () => ({
      all: visible.length,
      active: filterPayrollQueueTasks(visible, 'active', '').length,
      waiting: filterPayrollQueueTasks(visible, 'waiting', '').length,
      completed: filterPayrollQueueTasks(visible, 'completed', '').length,
      issue: filterPayrollQueueTasks(visible, 'issue', '').length,
    }),
    [visible],
  );

  const selected =
    filteredVisible.find(task => task.id === selectedId) ||
    visible.find(task => task.id === selectedId) ||
    visible.find(task => task.batch_id === value?.id) ||
    visible.find(payrollQueueRunning) ||
    visible[0];
  useEffect(() => {
    if (selected && selected.id !== selectedId) setSelectedId(selected.id);
  }, [selected?.id, selectedId]);

  useEffect(() => {
    const id = focusBatchRef.current;
    if (!id || !tasks.length) return;
    const index = filteredVisible.findIndex(task => task.id === id);
    if (index < 0) return;
    focusBatchRef.current = '';
    setQueuePage(Math.floor(index / queuePageSize) + 1);
    setSelectedId(id);
  }, [tasks, filteredVisible, queuePageSize]);

  const chosen = visible.filter(task => checked.includes(task.id));
  const downloadable = (chosen.length ? chosen : filteredVisible).filter(
    task => task.status === 'completed' && task.batch_id,
  );
  const stoppableChosen = chosen.filter(task => payrollQueueRunning(task) && task.status !== 'stopping');
  const deletableChosen = chosen.filter(canPermanentlyDeletePayrollTask);

  const openPermanentDelete = (targets: PayrollQueueTask[]) => {
    const deletable = targets.filter(canPermanentlyDeletePayrollTask);
    if (!deletable.length) {
      pushToast('执行中或排队中的任务请先停止后再彻底删除。', 'info');
      return;
    }
    if (deletable.length < targets.length) {
      pushToast(`已自动跳过 ${targets.length - deletable.length} 项执行中批次，仅对已结束批次执行彻底删除。`, 'info');
    }
    setDeleteFiles(true);
    setDeleteTargets(deletable);
  };

  const act = async (work: () => Promise<void>) => {
    if (guard.current) return;
    guard.current = true;
    setBusy(true);
    setError('');
    try {
      await work();
    } catch (e) {
      const msg = e instanceof Error ? e.message : '操作未完成';
      setError(msg);
      pushToast(msg, 'error');
    } finally {
      guard.current = false;
      setBusy(false);
    }
  };

  const upload = async (files: { file: File; relativePath: string }[]) => {
    if (uploading) return;
    setUploading(true);
    setError('');
    try {
      const duplicates = detectDuplicateUploadNames(
        files.map(f => f.relativePath || f.file.name),
        visible,
      );
      if (duplicates.length) {
        pushToast(`提醒：队列中已存在同名模板（${duplicates.slice(0, 2).join('、')}），请注意核对避免重复结算。`, 'info');
      }
      const previous = new Set(tasks.map(task => task.id));
      await onUploadFiles(files);
      if (hidden) {
        setHidden(false);
        return;
      }
      const next = await refresh(true);
      const added = next?.filter(task => !previous.has(task.id)) || [];
      if (added.length) {
        setSelectedId(added[0].id);
        setQueueFilterTab('all');
        setQueueSearch('');
        setCityFilter('');
        setModeFilter('');
        setMissingApprovalOnly(false);
        setAlertOnly(false);
        // 队列按提交时间倒序，新提交批次始终位于第 1 页顶部
        setQueuePage(1);
        pushToast(`已加入 ${added.length} 个核算任务，请逐行填写审批编号。`);
      }
    } catch (e) {
      const msg = e instanceof Error ? e.message : '资料上传未完成';
      setError(msg);
      pushToast(msg, 'error');
    } finally {
      setUploading(false);
    }
  };

  const updateApproval = async (task: PayrollQueueTask, code: string) => {
    setError('');
    try {
      const response = await request(`${API}/${task.id}/approval`, { approval_code: code });
      await response.json().catch(() => ({}));
      pushToast('审批编号已保存');
      await refresh();
    } catch (e) {
      const msg = e instanceof Error ? e.message : '审批编号保存失败';
      setError(msg);
      pushToast(msg, 'error');
      throw e;
    }
  };

  const copyApproval = (code: string) => {
    void copyTextToClipboard(code).then(ok => {
      if (ok) pushToast(`已复制审批编号「${code}」`);
      else pushToast('复制失败，请手动选中复制', 'error');
    });
  };

  const stop = (task: PayrollQueueTask) =>
    void act(async () => {
      if (task.legacy) {
        await request('/api/workbench/task-center/stop', { id: 'payroll_' + task.batch_id });
        onPreparationChange(await (await request(`/api/parttime/preparations/${task.batch_id}`)).json());
      } else {
        await request(`${API}/${task.id}/stop`, {});
      }
      pushToast('已提交停止指令', 'info');
      await refresh();
    });

  const batchStop = (targets: PayrollQueueTask[]) =>
    void act(async () => {
      if (!targets.length) return;
      for (const task of targets) {
        if (task.legacy) {
          await request('/api/workbench/task-center/stop', { id: 'payroll_' + task.batch_id });
        } else {
          await request(`${API}/${task.id}/stop`, {});
        }
      }
      setChecked([]);
      pushToast(`已批量提交 ${targets.length} 条批次的停止请求`, 'info');
      await refresh();
    });

  const retryTask = (task: PayrollQueueTask) =>
    void act(async () => {
      await request(`${API}/${task.id}/retry`, {});
      pushToast('已重新提交核算请求');
      await refresh();
    });

  const confirmDeductions = (task: PayrollQueueTask) =>
    void act(async () => {
      await request(`${API}/${task.id}/confirm-deductions`, {});
      pushToast('已确认扣款口径，核算继续推进');
      await refresh();
    });

  const download = (task: PayrollQueueTask) =>
    void act(async () => {
      const response = await request(
        `/api/fengshen-downloads/delivery-download?batch_id=${encodeURIComponent(task.batch_id!)}`,
      );
      const filename = resolveDownloadFilename(
        response,
        task.template_name.replace(/\.xlsx?$/i, '') + '_核算结果.xlsx',
      );
      saveDownloadBlob(await readDownloadResponse(response, filename), filename);
      pushToast('已发起成品下载');
    });

  const fetchMaterialFiles = async (task: PayrollQueueTask, kind: string): Promise<MaterialFileEntry[]> => {
    if (!task.batch_id) return [];
    const response = await request(
      `/api/parttime/preparations/${encodeURIComponent(task.batch_id)}/materials/${encodeURIComponent(kind)}/files`,
    );
    const data = await response.json();
    return Array.isArray(data?.files) ? data.files : [];
  };

  const downloadMaterial = async (task: PayrollQueueTask, kind: string, file?: MaterialFileEntry) => {
    if (!task.batch_id) return;
    const query = file?.id ? `?file_id=${encodeURIComponent(file.id)}` : '';
    const response = await request(
      `/api/parttime/preparations/${encodeURIComponent(task.batch_id)}/materials/${encodeURIComponent(kind)}/download${query}`,
    );
    const fallbackName = file?.name || `${kind}_源数据.zip`;
    const filename = resolveDownloadFilename(response, fallbackName);
    saveDownloadBlob(await readDownloadResponse(response, filename), filename);
    pushToast(`已发起下载：${filename}`);
  };

  const openMaterialsDirectory = async (task: PayrollQueueTask) => {
    if (!task.batch_id) return;
    await act(async () => {
      const response = await request(
        `/api/parttime/preparations/${encodeURIComponent(task.batch_id)}/materials/open-dir`,
        {},
      );
      const data = await response.json().catch(() => ({}));
      if (data?.opened) {
        pushToast('已打开本地资料目录');
      } else if (data?.path) {
        pushToast(`资料目录：${data.path}`);
      }
    });
  };

  const downloadAllMaterials = async (task: PayrollQueueTask) => {
    if (!task.batch_id) return;
    await act(async () => {
      const response = await request(
        `/api/parttime/preparations/${encodeURIComponent(task.batch_id)}/materials/download-all`,
      );
      const city = task.plan?.city || '兼职';
      const fallbackName = `${city}_核算资料包.zip`;
      const filename = resolveDownloadFilename(response, fallbackName);
      saveDownloadBlob(await readDownloadResponse(response, filename), filename);
      pushToast(`已打包下载：${filename}`);
    });
  };

  const directory = (task: PayrollQueueTask) =>
    void act(async () => {
      const recordKey = 'payroll_' + task.batch_id;
      try {
        await request('/api/workbench/task-center/directory/open', { record_id: recordKey });
        pushToast('已打开本地结果目录');
        return;
      } catch {
        // Non-Windows or LAN remote client: fallback to fetching path & copying
      }
      const resp = await request(
        `/api/workbench/task-center/directory?record_id=${encodeURIComponent(recordKey)}`,
      );
      const info = await resp.json();
      if (info.path && navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        try {
          await navigator.clipboard.writeText(info.path);
          pushToast(`已复制结果目录路径：${info.path}`);
          return;
        } catch {
          // fallback below
        }
      }
      pushToast(`结果目录路径：${info.path || '暂不可用'}`, 'info');
    });

  const restore = (entries: PayrollQueueTask[]) =>
    void act(async () => {
      await request(API + '/visibility', { ids: entries.map(task => task.id), restore: true });
      setChecked([]);
      pushToast(`已恢复 ${entries.length} 条核算批次`);
      await refresh();
    });

  const hasRunningPostAction = useMemo(
    () =>
      Object.values(priceRefreshStates).some(s => s.status === 'running') ||
      Object.values(problemExcludeStates).some(s => s.status === 'running') ||
      tasks.some(
        t =>
          t.post_actions?.refresh_price?.status === 'running' ||
          t.post_actions?.exclude_problems?.status === 'running',
      ),
    [priceRefreshStates, problemExcludeStates, tasks],
  );

  useEffect(() => {
    if (!hasRunningPostAction) return;
    const iv = setInterval(() => {
      void refresh(true);
    }, 1200);
    return () => clearInterval(iv);
  }, [hasRunningPostAction, refresh]);

  useEffect(() => {
    return () => {
      for (const timer of Object.values(priceRefreshTimersRef.current)) {
        clearTimeout(timer);
      }
      priceRefreshTimersRef.current = {};
    };
  }, []);

  const emitTaskAlert = useCallback(
    (
      task: PayrollQueueTask,
      actionTag: string,
      status: 'completed' | 'error',
      title: string,
      subtitle: string,
      extra?: { needsAuth?: boolean; authSystem?: string; canOpenDir?: boolean },
    ) => {
      const recordId = task.batch_id ? `payroll_${task.batch_id}` : task.id;
      window.dispatchEvent(
        new CustomEvent('workbench:task-alert', {
          detail: {
            key: `payroll:${actionTag}:${task.id}:${Date.now()}`,
            taskId: recordId,
            kind: status === 'completed' ? 'completed' : 'blocked',
            title,
            subtitle,
            status,
            canOpenDir: extra?.canOpenDir ?? (status === 'completed' && Boolean(task.batch_id)),
            needsAuth: extra?.needsAuth,
            authSystem: extra?.authSystem,
            createdAt: Date.now(),
            payrollBatchId: task.id,
          },
        }),
      );
    },
    [],
  );

  const runInlinePriceRefresh = useCallback(
    async (task: PayrollQueueTask, targets: ('price' | 'binding')[] = ['price', 'binding']) => {
      if (priceRefreshStates[task.id]?.status === 'running') return;
      if (priceRefreshTimersRef.current[task.id]) {
        clearTimeout(priceRefreshTimersRef.current[task.id]);
        delete priceRefreshTimersRef.current[task.id];
      }
      const startedAtIso = new Date().toISOString();
      setPriceRefreshStates(prev => ({
        ...prev,
        [task.id]: { status: 'running', createdAt: startedAtIso },
      }));
      setSelectedId(task.id);
      setDetailTab('refresh-price');
      setDetailTaskId(task.id);
      const cityLabel = task.plan?.city || taskLabel(task);
      const alertTitle = `${cityLabel} · 数据重刷`;
      try {
        const res = await api.current(`${API}/${encodeURIComponent(task.id)}/refresh-price`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ targets }),
          signal: AbortSignal.timeout(240000),
        });
        const rawText = await res.text().catch(() => '');
        let data: any = {};
        if (rawText) {
          try {
            data = JSON.parse(rawText);
          } catch {
            data = {};
          }
        }
        if (res.status === 401) {
          const authMsg = typeof data.detail === 'string' ? data.detail : '蓝橙登录已失效，请先登录蓝橙后再试';
          setPriceRefreshStates(prev => ({
            ...prev,
            [task.id]: { status: 'error', message: authMsg, createdAt: startedAtIso },
          }));
          pushToast(`${alertTitle}失败：${authMsg}`, 'error');
          emitTaskAlert(task, 'refresh-price', 'error', alertTitle, authMsg, {
            needsAuth: true,
            authSystem: 'lanorange_mdr',
            canOpenDir: false,
          });
          void refresh(true);
          return;
        }
        if (!res.ok) {
          const errMsg =
            typeof data.detail === 'string' && data.detail.trim()
              ? data.detail.trim()
              : typeof data.message === 'string' && data.message.trim()
                ? data.message.trim()
                : rawText.trim()
                  ? `服务返回错误（HTTP ${res.status}）：${rawText.trim().slice(0, 120)}`
                  : `兼职价格重刷执行失败（HTTP ${res.status}）`;
          setPriceRefreshStates(prev => ({
            ...prev,
            [task.id]: { status: 'error', message: errMsg, createdAt: startedAtIso },
          }));
          pushToast(`${alertTitle}失败：${errMsg}`, 'error');
          emitTaskAlert(task, 'refresh-price', 'error', alertTitle, errMsg, { canOpenDir: false });
          void refresh(true);
          return;
        }
        const rawMsg = String(data.message || '已自动拉取蓝橙最新兼职价格档案并更新成品');
        const cleanMsg = rawMsg.replace(/^\[兼职价格重刷\]\s*/, '');
        setPriceRefreshStates(prev => ({
          ...prev,
          [task.id]: { status: 'success', message: cleanMsg, createdAt: startedAtIso },
        }));
        pushToast(`${alertTitle}已完成`);
        emitTaskAlert(task, 'refresh-price', 'completed', alertTitle, cleanMsg, {
          canOpenDir: Boolean(task.batch_id),
        });
        void refresh(true);
        priceRefreshTimersRef.current[task.id] = setTimeout(() => {
          setPriceRefreshStates(prev => {
            if (prev[task.id]?.status !== 'success') return prev;
            const next = { ...prev };
            delete next[task.id];
            return next;
          });
          delete priceRefreshTimersRef.current[task.id];
        }, 4000);
      } catch (err) {
        const errMsg = err instanceof Error ? err.message : '兼职价格重刷执行失败';
        setPriceRefreshStates(prev => ({
          ...prev,
          [task.id]: { status: 'error', message: errMsg, createdAt: startedAtIso },
        }));
        pushToast(`${alertTitle}失败：${errMsg}`, 'error');
        emitTaskAlert(task, 'refresh-price', 'error', alertTitle, errMsg, { canOpenDir: false });
        void refresh(true);
      }
    },
    [emitTaskAlert, priceRefreshStates, pushToast, refresh],
  );

  const runInlineProblemExclude = useCallback(
    async (task: PayrollQueueTask, file: File) => {
      if (problemExcludeStates[task.id]?.status === 'running') return;
      if (problemExcludeTimersRef.current[task.id]) {
        clearTimeout(problemExcludeTimersRef.current[task.id]);
        delete problemExcludeTimersRef.current[task.id];
      }
      const startedAtIso = new Date().toISOString();
      setProblemExcludeStates(prev => ({
        ...prev,
        [task.id]: { status: 'running', createdAt: startedAtIso, attachmentName: file.name },
      }));
      setSelectedId(task.id);
      setDetailTab('exclude-problems');
      setDetailTaskId(task.id);
      const cityLabel = task.plan?.city || taskLabel(task);
      const alertTitle = `${cityLabel} · 问题单剔除`;
      try {
        const formData = new FormData();
        formData.append('file', file);
        const res = await api.current(`${API}/${encodeURIComponent(task.id)}/exclude-problems`, {
          method: 'POST',
          body: formData,
          signal: AbortSignal.timeout(180000),
        });
        const rawText = await res.text().catch(() => '');
        let data: any = {};
        if (rawText) {
          try {
            data = JSON.parse(rawText);
          } catch {
            data = {};
          }
        }
        if (!res.ok) {
          const errMsg =
            typeof data.detail === 'string' && data.detail.trim()
              ? data.detail.trim()
              : typeof data.message === 'string' && data.message.trim()
                ? data.message.trim()
                : rawText.trim()
                  ? `服务返回错误（HTTP ${res.status}）：${rawText.trim().slice(0, 120)}`
                  : `问题单剔除执行失败（HTTP ${res.status}）`;
          setProblemExcludeStates(prev => ({
            ...prev,
            [task.id]: { status: 'error', message: errMsg, createdAt: startedAtIso, attachmentName: file.name },
          }));
          pushToast(`${alertTitle}失败：${errMsg}`, 'error');
          emitTaskAlert(task, 'exclude-problems', 'error', alertTitle, errMsg, { canOpenDir: false });
          void refresh(true);
          return;
        }
        const rawMsg = String(data.message || '问题单剔除已完成');
        const cleanMsg = rawMsg.replace(/^\[问题单剔除\]\s*/, '');
        setProblemExcludeStates(prev => ({
          ...prev,
          [task.id]: { status: 'success', message: cleanMsg, createdAt: startedAtIso, attachmentName: file.name },
        }));
        pushToast(`${alertTitle}已完成`);
        emitTaskAlert(task, 'exclude-problems', 'completed', alertTitle, cleanMsg, {
          canOpenDir: Boolean(task.batch_id),
        });
        void refresh(true);
        problemExcludeTimersRef.current[task.id] = setTimeout(() => {
          setProblemExcludeStates(prev => {
            if (prev[task.id]?.status !== 'success') return prev;
            const next = { ...prev };
            delete next[task.id];
            return next;
          });
          delete problemExcludeTimersRef.current[task.id];
        }, 4000);
      } catch (err) {
        const errMsg = err instanceof Error ? err.message : '问题单剔除执行失败';
        setProblemExcludeStates(prev => ({
          ...prev,
          [task.id]: { status: 'error', message: errMsg, createdAt: startedAtIso, attachmentName: file.name },
        }));
        pushToast(`${alertTitle}失败：${errMsg}`, 'error');
        emitTaskAlert(task, 'exclude-problems', 'error', alertTitle, errMsg, { canOpenDir: false });
        void refresh(true);
      }
    },
    [emitTaskAlert, problemExcludeStates, pushToast, refresh],
  );

  const triggerExcludeFilePicker = useCallback((task: PayrollQueueTask) => {
    pendingExcludeTaskRef.current = task;
    if (excludeFileInputRef.current) {
      excludeFileInputRef.current.value = '';
      excludeFileInputRef.current.click();
    }
  }, []);

  const detailTask = detailTaskId
    ? filteredVisible.find(task => task.id === detailTaskId) || visible.find(task => task.id === detailTaskId) || null
    : null;

  const hasActiveFilters =
    queueFilterTab !== 'all' || !!queueSearch || !!cityFilter || !!modeFilter || missingApprovalOnly || alertOnly;

  const queueEmptyState = loading && !visible.length ? (
    <SkeletonRows rows={5} columns={6} label="核算批次加载中" />
  ) : !visible.length ? (
    <div className="pq-empty">
      <FileSpreadsheet size={28} />
      <strong>{hidden ? '暂无已移出批次' : '暂无核算批次'}</strong>
      <p>
        {hidden
          ? '移出的任务会保留在此，可随时恢复。'
          : '上传 .xlsx 模板文件将自动核算，上传含模板及补充资料的文件夹将按手动核算处理；支持多模板和在执行中继续添加。'}
      </p>
    </div>
  ) : (
    <div className="pq-empty">
      <FileSpreadsheet size={26} />
      <strong>当前筛选下没有匹配的核算批次</strong>
      <p>可切换状态分类、城市或清空筛选条件，恢复查看全部 {visible.length} 个批次。</p>
      <button
        type="button"
        className="wbx-btn wbx-btn--sm"
        onClick={() => {
          setQueueFilterTab('all');
          setQueueSearch('');
          setCityFilter('');
          setModeFilter('');
          setMissingApprovalOnly(false);
          setAlertOnly(false);
        }}
      >
        重置队列筛选
      </button>
    </div>
  );

  return (
    <div className="pq-workbench wbx-payroll">
      {/* 1. 可折叠的一站式上传工作台（高频核对时一键收起释放首屏空间） */}
      <section className={`pq-intake${intakeCollapsed ? ' is-collapsed' : ''}`} aria-label="添加核算任务">
        {intakeCollapsed ? (
          <div className="pq-intake-compact">
            <div className="pq-intake-compact__left">
              <UploadCloud size={15} aria-hidden="true" />
              <span>新增核算批次</span>
              <small>支持拖入或点选 .xlsx 模板与手动资料文件夹</small>
            </div>
            <div className="pq-intake-compact__right">
              <button
                type="button"
                className="wbx-btn wbx-btn--sm"
                onClick={() => setTemplates(true)}
              >
                <FileSpreadsheet size={13} aria-hidden="true" />
                <span>标准模板</span>
              </button>
              <button
                type="button"
                className="wbx-btn wbx-btn--primary wbx-btn--sm"
                onClick={() => setIntakeCollapsed(false)}
              >
                <ChevronDown size={13.5} aria-hidden="true" />
                <span>展开上传区</span>
              </button>
            </div>
          </div>
        ) : (
          <div className="pq-intake-expanded">
            <ControlPanel
              onUploadFiles={upload}
              onOpenTemplates={() => setTemplates(true)}
              isRunning={uploading}
              matchModeOption={
                <div
                  className="pq-match-segment"
                  role="group"
                  aria-label="核算模式"
                  title={'默认自动：小象按团队+ID，闪购按骑手ID\n点击手动指定，再次点击恢复自动'}
                >
                  <button
                    type="button"
                    className={`pq-match-segment__btn${matchMode === 'station_id' ? ' is-active' : ''}`}
                    aria-pressed={matchMode === 'station_id'}
                    disabled={uploading}
                    onClick={() =>
                      onConfigChange({
                        payrollMatchMode: matchMode === 'station_id' ? 'auto' : 'station_id',
                        enableCrossStationMerge: false,
                      })
                    }
                  >
                    团队名称+骑手ID
                  </button>
                  <button
                    type="button"
                    className={`pq-match-segment__btn${matchMode === 'id_only' ? ' is-active' : ''}`}
                    aria-pressed={matchMode === 'id_only'}
                    disabled={uploading}
                    onClick={() =>
                      onConfigChange({
                        payrollMatchMode: matchMode === 'id_only' ? 'auto' : 'id_only',
                        enableCrossStationMerge: false,
                      })
                    }
                  >
                    骑手ID
                  </button>
                  <button
                    type="button"
                    className={`pq-match-segment__btn${matchMode === 'cross_station' ? ' is-active' : ''}`}
                    aria-pressed={matchMode === 'cross_station'}
                    disabled={uploading}
                    onClick={() => {
                      const nextMode = matchMode === 'cross_station' ? 'auto' : 'cross_station';
                      onConfigChange({
                        payrollMatchMode: nextMode,
                        enableCrossStationMerge: nextMode === 'cross_station',
                      });
                    }}
                  >
                    跨站合并
                  </button>
                </div>
              }
              separationOption={
                <div className="pq-intake-flags">
                  <label
                    className="pq-intake-option"
                    title="仅对自动风神核算生效；取消勾选则下载全部站点。"
                  >
                    <input
                      type="checkbox"
                      aria-label="排除取分离站点"
                      checked={excludeSeparation}
                      disabled={uploading}
                      onChange={event => onConfigChange({ payrollExcludeSeparation: event.target.checked })}
                    />
                    <span>排除取分离</span>
                  </label>
                  <label
                    className="pq-intake-option"
                    title="勾选后跳过骑手支付绑定拉取且无需商翼认证，绑定相关列留空（默认不勾选）。"
                  >
                    <input
                      type="checkbox"
                      aria-label="跳过支付绑定"
                      checked={skipPaymentBinding}
                      disabled={uploading}
                      onChange={event => onConfigChange(
                        event.target.checked
                          ? { payrollSkipPaymentBinding: true, payrollForceRefreshBinding: false }
                          : { payrollSkipPaymentBinding: false }
                      )}
                    />
                    <span>跳过支付绑定</span>
                  </label>
                  <label
                    className="pq-intake-option"
                    title="勾选后跳过商翼 15 分钟缓存实时重拉；风神员工档案默认复用 24 小时全局缓存（免重复短信验证），超时自动更新。"
                  >
                    <input
                      type="checkbox"
                      aria-label="强制刷新绑定"
                      checked={forceRefreshBinding && !skipPaymentBinding}
                      disabled={uploading || skipPaymentBinding}
                      onChange={event => onConfigChange({ payrollForceRefreshBinding: event.target.checked })}
                    />
                    <span>强制刷新绑定</span>
                  </label>
                  <label
                    className="pq-intake-option"
                    title="开启后扫描同项目/同城市/同年月归类目录拦截重复核算运单（默认关闭）。"
                  >
                    <input
                      type="checkbox"
                      aria-label="防重拦截"
                      checked={enableInterceptor}
                      disabled={uploading}
                      onChange={event => onConfigChange({ enableInterceptor: event.target.checked })}
                    />
                    <span>防重拦截</span>
                  </label>
                </div>
              }
              collapseAction={
                visible.length > 0 ? (
                  <button
                    type="button"
                    className="pq-intake-toggle"
                    title="收起上传区以释放列表首屏空间"
                    aria-label="收起上传区"
                    onClick={() => setIntakeCollapsed(true)}
                  >
                    <ChevronUp size={13.5} aria-hidden="true" />
                    <span>收起</span>
                  </button>
                ) : undefined
              }
            />
          </div>
        )}
      </section>

      {error && (
        <p className="pq-message is-error" role="alert">
          {error}
        </p>
      )}
      {loadError && (
        <p className="pq-message" role="status">
          {loadError}；现有记录保留，系统会继续更新。
        </p>
      )}

      {/* 2. 常驻兼职核算队列 */}
      <section className="pq-queue" aria-label="兼职核算队列" aria-busy={loading}>
        <header className="pq-queue-heading">
          <div className="pq-queue-title-group">
            <h3>
              {hidden ? '已移出批次' : '兼职核算队列'}
              <span className="tabular-nums">{visible.length}</span>
            </h3>
            {visible.length > 0 && (
              <div className="pq-inline-summary tabular-nums" aria-label="当前筛选批次汇总">
                <span>
                  共 <strong>{summary.count}</strong> 批
                </span>
                <span className="pq-summary-strip__dot" aria-hidden="true">·</span>
                <span>
                  <strong>{summary.applicants.toLocaleString('zh-CN')}</strong> 人
                </span>
                {(summary.reviewAlertCount > 0 || alertOnly) && (
                  <button
                    type="button"
                    className={`pq-summary-toggle is-warn${alertOnly ? ' is-active' : ''}`}
                    aria-pressed={alertOnly}
                    onClick={() => {
                      setAlertOnly(prev => !prev);
                      setQueuePage(1);
                    }}
                  >
                    <span>预警</span>
                    <strong className="tabular-nums">{summary.reviewAlertCount}</strong>
                  </button>
                )}
                {hasActiveFilters && (
                  <button
                    type="button"
                    className="wb-link pq-reset-filter-link"
                    onClick={() => {
                      setQueueFilterTab('all');
                      setQueueSearch('');
                      setCityFilter('');
                      setModeFilter('');
                      setMissingApprovalOnly(false);
                      setAlertOnly(false);
                      setQueuePage(1);
                    }}
                  >
                    重置筛选
                  </button>
                )}
              </div>
            )}
          </div>
          <div className="pq-queue-actions">
            {!hidden && !chosen.length && !!downloadable.length && (
              <button
                type="button"
                className="wbx-btn wbx-btn--primary wbx-btn--sm"
                disabled={busy}
                onClick={() =>
                  void act(async () => {
                    if (downloadable.length === 1) {
                      const response = await request(
                        `/api/fengshen-downloads/delivery-download?batch_id=${encodeURIComponent(downloadable[0].batch_id!)}`,
                      );
                      const filename = resolveDownloadFilename(response, '薪资核算结果.xlsx');
                      saveDownloadBlob(await readDownloadResponse(response, filename), filename);
                    } else {
                      const queueEntries = downloadable.filter(task => !task.legacy);
                      if (queueEntries.length !== downloadable.length) {
                        throw Error('历史批次请在对应行单独下载；其余任务可勾选后批量下载。');
                      }
                      const response = await request(API + '/bundle', {
                        ids: queueEntries.map(task => task.id),
                      });
                      saveDownloadBlob(
                        await readDownloadResponse(response, '批量薪资核算结果.zip'),
                        '批量薪资核算结果.zip',
                      );
                    }
                    pushToast('已发起成品包下载');
                  })
                }
              >
                <Download size={13.5} />
                <span>下载已完成</span>
                <span className="pq-action-count tabular-nums">{downloadable.length}</span>
              </button>
            )}
            <button
              type="button"
              className={`wbx-btn wbx-btn--sm${hidden ? ' wbx-btn--secondary' : ''}`}
              onClick={() => {
                setHidden(previous => !previous);
                setQueuePage(1);
                setDetailTaskId('');
              }}
            >
              <ArchiveRestore size={13} aria-hidden="true" />
              <span>{hidden ? '返回队列' : '已移出'}</span>
            </button>
          </div>
        </header>

        {chosen.length > 0 && (
          <div className="pq-batchbar" role="region" aria-label="批量操作栏">
            <strong className="tabular-nums">已选 {chosen.length} 项</strong>
            {hidden ? (
              <>
                <button
                  type="button"
                  className="wbx-btn wbx-btn--sm wbx-btn--primary"
                  disabled={busy}
                  onClick={() => restore(chosen)}
                >
                  恢复已选
                </button>
                <button
                  type="button"
                  className="wbx-btn wbx-btn--sm wbx-btn--danger"
                  disabled={busy || !deletableChosen.length}
                  title={deletableChosen.length ? `彻底删除 ${deletableChosen.length} 项` : '所选任务正在执行中，请先停止'}
                  onClick={() => openPermanentDelete(chosen)}
                >
                  <Trash2 size={13} aria-hidden="true" />
                  <span>彻底删除{deletableChosen.length ? ` (${deletableChosen.length})` : ''}</span>
                </button>
              </>
            ) : (
              <>
                <button
                  type="button"
                  className="wbx-btn wbx-btn--primary wbx-btn--sm"
                  disabled={busy || !downloadable.length}
                  title={downloadable.length ? `下载已选的 ${downloadable.length} 个已完成批次` : '所选批次暂无可下载的已完成结果'}
                  onClick={() =>
                    void act(async () => {
                      if (!downloadable.length) return;
                      if (downloadable.length === 1) {
                        const response = await request(
                          `/api/fengshen-downloads/delivery-download?batch_id=${encodeURIComponent(downloadable[0].batch_id!)}`,
                        );
                        saveDownloadBlob(await readDownloadResponse(response, '薪资核算结果.zip'), '薪资核算结果.zip');
                      } else {
                        const queueEntries = downloadable.filter(task => !task.legacy);
                        if (queueEntries.length !== downloadable.length) {
                          throw Error('历史批次请在对应行单独下载；其余任务可勾选后批量下载。');
                        }
                        const response = await request(API + '/bundle', {
                          ids: queueEntries.map(task => task.id),
                        });
                        saveDownloadBlob(
                          await readDownloadResponse(response, '批量薪资核算结果.zip'),
                          '批量薪资核算结果.zip',
                        );
                      }
                      pushToast('已发起成品包下载');
                    })
                  }
                >
                  <Download size={13.5} />
                  <span>下载已选结果{downloadable.length > 0 ? ` (${downloadable.length})` : ''}</span>
                </button>
                {stoppableChosen.length > 0 && (
                  <button
                    type="button"
                    className="wbx-btn wbx-btn--danger wbx-btn--sm"
                    disabled={busy}
                    onClick={() => batchStop(stoppableChosen)}
                  >
                    <Square size={11.5} aria-hidden="true" />
                    <span>批量停止 ({stoppableChosen.length})</span>
                  </button>
                )}
                <button
                  type="button"
                  className="wbx-btn wbx-btn--sm"
                  disabled={busy}
                  onClick={() => setRemoveTargets(chosen)}
                >
                  移出已选
                </button>
                <button
                  type="button"
                  className="wbx-btn wbx-btn--sm wbx-btn--danger"
                  disabled={busy || !deletableChosen.length}
                  title={deletableChosen.length ? `彻底删除 ${deletableChosen.length} 项` : '所选任务正在执行中，请先停止'}
                  onClick={() => openPermanentDelete(chosen)}
                >
                  <Trash2 size={13} aria-hidden="true" />
                  <span>彻底删除{deletableChosen.length ? ` (${deletableChosen.length})` : ''}</span>
                </button>
              </>
            )}
            <button type="button" className="wb-link" onClick={() => setChecked([])}>
              取消选择
            </button>
          </div>
        )}

        {(() => {
          const waiting = visible.find(task => task.preparation?.execution?.waiting_verification);
          if (!waiting) return null;
          return (
            <div className="wbx-payroll__verify-banner" role="status">
              <div className="wbx-payroll__verify-banner-copy">
                <ShieldAlert size={15} />
                <span>等待骑手信息导出验证，完成后自动继续。</span>
                <span className="wbx-hint">收起验证窗口会保留等待。</span>
              </div>
              <button
                type="button"
                className="wbx-btn wbx-btn--sm wbx-payroll__verify-btn"
                onClick={onOpenFengshenLogin}
              >
                打开验证码窗口
              </button>
            </div>
          );
        })()}

        {/* 3. 单行多维筛选栏（状态页签 + 搜索 + 城市 / 类型 / 排序） */}
        <div className="wbx-payroll__filter-bar">
            <div className="wbx-payroll__tabs" role="tablist" aria-label="按队列状态筛选">
              {(
                [
                  ['all', '全部', tabCounts.all],
                  ['active', '执行中', tabCounts.active],
                  ['waiting', '待处理', tabCounts.waiting],
                  ['completed', '已完成', tabCounts.completed],
                  ['issue', '异常/已结束', tabCounts.issue],
                ] as const
              ).map(([key, label, count]) => (
                <button
                  key={key}
                  type="button"
                  role="tab"
                  aria-selected={queueFilterTab === key}
                  className={`wbx-payroll__tab ${queueFilterTab === key ? 'is-active' : ''}`}
                  onClick={() => {
                    setQueueFilterTab(key);
                    setQueuePage(1);
                    setChecked([]);
                  }}
                >
                  <span>{label}</span>
                  <span className="wbx-payroll__tab-count tabular-nums">{count}</span>
                </button>
              ))}
            </div>

            <div className="wbx-payroll__filter-controls">
              <label className="wbx-payroll__search">
                <Search size={13.5} />
                <input
                  type="search"
                  value={queueSearch}
                  onChange={e => {
                    setQueueSearch(e.target.value);
                    setQueuePage(1);
                  }}
                  placeholder="搜索审批编号、城市或模板…"
                  aria-label="筛选核算批次"
                />
              </label>

              <select
                className="wb-select wbx-payroll__select"
                aria-label="按城市筛选"
                value={cityFilter}
                onChange={e => {
                  setCityFilter(e.target.value);
                  setQueuePage(1);
                  setChecked([]);
                }}
              >
                <option value="">全部城市</option>
                {availableCities.map(city => (
                  <option key={city} value={city}>
                    {city}
                  </option>
                ))}
              </select>

              <select
                className="wb-select wbx-payroll__select"
                aria-label="按核算类型筛选"
                value={modeFilter}
                onChange={e => {
                  setModeFilter(e.target.value);
                  setQueuePage(1);
                  setChecked([]);
                }}
              >
                <option value="">全部类型</option>
                <option value="周结">周结</option>
                <option value="半月结">半月结</option>
                <option value="月结">月结</option>
                <option value="全职">全职</option>
                <option value="日结">日结</option>
              </select>

              <select
                className="wb-select wbx-payroll__select"
                aria-label="核算批次排序"
                value={sortKey}
                onChange={e => setSortKey(e.target.value as PayrollSortKey)}
              >
                <option value="default">按提交时间</option>
                <option value="generated_desc">按生成时间降序</option>
                <option value="applicants_desc">按人数降序</option>
                <option value="elapsed_desc">按用时降序</option>
              </select>
            </div>
          </div>
        <PayrollQueueTable
              tasks={pagedTasks}
              selectedId={selected?.id}
              activeDetailId={detailTaskId}
              onSelect={(id: string) => setSelectedId(id)}
              onOpenDetail={(id: string, tab?: PayrollDetailTab) => {
                setDetailTab(tab);
                setDetailTaskId(id);
              }}
              checked={checked}
              onCheck={id =>
                setChecked(previous =>
                  previous.includes(id) ? previous.filter(item => item !== id) : [...previous, id],
                )
              }
              onCheckAll={() => {
                const pageIds = pagedTasks.map(task => task.id);
                const allPageChecked = pageIds.length > 0 && pageIds.every(id => checked.includes(id));
                setChecked(previous =>
                  allPageChecked
                    ? previous.filter(id => !pageIds.includes(id))
                    : Array.from(new Set([...previous, ...pageIds])),
                );
              }}
              onStop={stop}
              onRemove={setRemoveTargets}
              onPermanentDelete={openPermanentDelete}
              onDownload={download}
              onOpenDirectory={directory}
              onRefreshPrice={task => {
                setRefreshTargetPrice(true);
                setRefreshTargetBinding(true);
                setDataRefreshDialogTask(task);
              }}
              onExcludeProblems={triggerExcludeFilePicker}
              priceRefreshStates={priceRefreshStates}
              problemExcludeStates={problemExcludeStates}
              onRestore={restore}
              onApproval={updateApproval}
              busy={busy}
              hidden={hidden}
              emptyState={queueEmptyState}
            />
            <footer className="wbx-payroll__pagination" aria-label="兼职核算队列分页">
              <div className="wbx-payroll__pagination-meta tabular-nums">
                <span>
                  {pagedQueue.total
                    ? `共 ${pagedQueue.total} 条 · 当前第 ${pagedQueue.startIndex + 1}-${pagedQueue.endIndex} 条`
                    : '共 0 条'}
                </span>
                <label className="wbx-payroll__page-size">
                  <span>每页</span>
                  <select
                    className="wb-select"
                    aria-label="核算队列每页条数"
                    value={queuePageSize}
                    onChange={e => {
                      setQueuePageSize(Number(e.target.value));
                      setQueuePage(1);
                    }}
                  >
                    <option value={10}>10 条</option>
                    <option value={20}>20 条</option>
                    <option value={50}>50 条</option>
                  </select>
                </label>
              </div>
              <div className="wbx-payroll__pagination-controls">
                <button
                  type="button"
                  className="wbx-btn wbx-btn--sm"
                  disabled={pagedQueue.page <= 1}
                  onClick={() => setQueuePage(Math.max(1, pagedQueue.page - 1))}
                >
                  上一页
                </button>
                <span className="tabular-nums wbx-payroll__page-indicator">
                  第 {pagedQueue.page} / {pagedQueue.totalPages} 页
                </span>
                <button
                  type="button"
                  className="wbx-btn wbx-btn--sm"
                  disabled={pagedQueue.page >= pagedQueue.totalPages}
                  onClick={() => setQueuePage(Math.min(pagedQueue.totalPages, pagedQueue.page + 1))}
                >
                  下一页
                </button>
              </div>
            </footer>
      </section>

      <PayrollBatchDetailDrawer
        task={detailTask}
        tasks={filteredVisible}
        initialTab={detailTab}
        busy={busy}
        priceRefreshing={Boolean(detailTask && priceRefreshStates[detailTask.id]?.status === 'running')}
        problemExcluding={Boolean(detailTask && problemExcludeStates[detailTask.id]?.status === 'running')}
        localPriceError={detailTask && priceRefreshStates[detailTask.id]?.status === 'error' ? priceRefreshStates[detailTask.id]?.message : undefined}
        localExcludeError={detailTask && problemExcludeStates[detailTask.id]?.status === 'error' ? problemExcludeStates[detailTask.id]?.message : undefined}
        onClose={() => {
          setDetailTaskId('');
          setDetailTab(undefined);
        }}
        onSelectTask={(id: string) => {
          setSelectedId(id);
          setDetailTab(undefined);
          setDetailTaskId(id);
        }}
        onDownload={download}
        onFetchMaterialFiles={fetchMaterialFiles}
        onDownloadMaterial={downloadMaterial}
        onOpenMaterialsDirectory={openMaterialsDirectory}
        onDownloadAllMaterials={downloadAllMaterials}
        onOpenDirectory={directory}
        onStop={stop}
        onRetry={retryTask}
        onConfirmDeductions={confirmDeductions}
        onSaveApproval={updateApproval}
        onCopyApproval={copyApproval}
        onOpenConnections={onOpenConnections}
        onOpenFengshenLogin={onOpenFengshenLogin}
        onOpenDeductions={onOpenDeductions}
        onNavigateTaskCenter={onNavigateTaskCenter}
        onPermanentDelete={task => openPermanentDelete([task])}
      />

      <input
        ref={excludeFileInputRef}
        type="file"
        accept=".xlsx,.xls"
        className="hidden"
        aria-label="选择问题单剔除附件"
        onChange={e => {
          const file = e.target.files?.[0];
          const targetTask = pendingExcludeTaskRef.current;
          pendingExcludeTaskRef.current = null;
          e.target.value = '';
          if (file && targetTask) {
            void runInlineProblemExclude(targetTask, file);
          }
        }}
      />

      {templates && (
        <WorkbenchDrawer title="系统模板" wide onClose={() => setTemplates(false)}>
          <SystemTemplatesPanel embeddedInDrawer onNavigatePayroll={() => setTemplates(false)} />
        </WorkbenchDrawer>
      )}

      {!!removeTargets.length && (
        <WorkbenchConfirmModal
          title={removeTargets.some(payrollQueueRunning) ? '停止并移出任务' : '移出任务列表'}
          description={`${removeTargets.length} 项核算批次将从共享列表移出；成品文件与处理记录均完整保留，可在「已移出」随时恢复。`}
          hint={removeTargets.some(payrollQueueRunning) ? '执行中或排队中的任务会先安全停止。' : undefined}
          items={removeTargets.map(t => `${t.approval_code || '待填编号'} · ${t.plan?.city || t.template_name || t.id}`)}
          confirmLabel="确认移出，保留文件"
          confirmTone="danger"
          busy={busy}
          error={error}
          onCancel={() => setRemoveTargets([])}
          onConfirm={() =>
            void act(async () => {
              const current = removeTargets.filter(task => !task.legacy);
              const old = removeTargets.filter(task => task.legacy);
              if (current.length) {
                await request(API + '/visibility', {
                  ids: current.map(task => task.id),
                  restore: false,
                  stop_first: true,
                });
              }
              if (old.length) {
                await request('/api/workbench/task-center/visibility', {
                  ids: old.map(task => 'payroll_' + task.batch_id),
                  restore: false,
                  stop_first: true,
                });
                setSkipLegacy(true);
              }
              if (detailTaskId && removeTargets.some(task => task.id === detailTaskId)) setDetailTaskId('');
              setRemoveTargets([]);
              setChecked([]);
              pushToast(`已移出 ${removeTargets.length} 条核算批次`);
              await refresh();
            })
          }
        />
      )}

      {!!deleteTargets.length && (
        <WorkbenchConfirmModal
          title="彻底删除核算批次"
          description={`将永久删除 ${deleteTargets.length} 项核算批次的队列记录，此操作不可撤销，且无法从「已移出」恢复。`}
          hint="执行中或排队中的任务需先停止后才能彻底删除。"
          items={deleteTargets.map(t => `${t.approval_code || '待填编号'} · ${t.plan?.city || t.template_name || t.id}`)}
          extraContent={
            <label className="wbx-modal__check">
              <input
                type="checkbox"
                checked={deleteFiles}
                disabled={busy}
                onChange={event => setDeleteFiles(event.target.checked)}
              />
              <span>同时清理该任务的本地结果目录与产出文件（取消勾选仅删除记录，保留本地文件）</span>
            </label>
          }
          confirmLabel="确认彻底删除"
          confirmTone="danger"
          busy={busy}
          error={error}
          onCancel={() => setDeleteTargets([])}
          onConfirm={() =>
            void act(async () => {
              const targetIds = new Set(deleteTargets.map(task => task.id));
              const current = deleteTargets.filter(task => !task.legacy);
              const old = deleteTargets.filter(task => task.legacy);
              if (current.length) {
                await request(API + '/delete', {
                  ids: current.map(task => task.id),
                  delete_files: deleteFiles,
                });
              }
              if (old.length) {
                await request('/api/workbench/task-center/delete', {
                  ids: old.map(task => 'payroll_' + task.batch_id),
                  delete_files: deleteFiles,
                });
                setSkipLegacy(true);
              }
              if (detailTaskId && targetIds.has(detailTaskId)) setDetailTaskId('');
              const count = deleteTargets.length;
              setDeleteTargets([]);
              setChecked(prev => prev.filter(id => !targetIds.has(id)));
              pushToast(
                deleteFiles
                  ? `已彻底删除 ${count} 条核算批次并清理本地结果目录`
                  : `已彻底删除 ${count} 条核算批次记录（本地文件已保留）`,
              );
              await refresh(true);
            })
          }
        />
      )}

      {dataRefreshDialogTask && (
        <WorkbenchConfirmModal
          title={`数据重刷 · ${dataRefreshDialogTask.plan?.city || taskLabel(dataRefreshDialogTask)}`}
          description="请选择本次需要重新拉取并同步回写工资表与复核摘要的数据项（原成品将自动备份）："
          extraContent={
            <div style={{ display: 'flex', flexDirection: 'column', gap: 10, marginTop: 8 }}>
              <label className="wbx-modal__check">
                <input
                  type="checkbox"
                  checked={refreshTargetPrice}
                  onChange={event => setRefreshTargetPrice(event.target.checked)}
                />
                <span>
                  <strong>单价重刷</strong>：拉取新蓝橙最新兼职价格档案，补齐无单价并更新调价变动（变动处标红）
                </span>
              </label>
              <label className="wbx-modal__check">
                <input
                  type="checkbox"
                  checked={refreshTargetBinding}
                  onChange={event => setRefreshTargetBinding(event.target.checked)}
                />
                <span>
                  <strong>支付绑定重刷</strong>：强制刷新商翼最新绑定与风神收薪/黑户代领（风神员工档案复用 24h 缓存，免短信验证），并同步更新复核摘要未绑名单
                </span>
              </label>
            </div>
          }
          confirmLabel="开始数据重刷"
          busy={!refreshTargetPrice && !refreshTargetBinding}
          onCancel={() => setDataRefreshDialogTask(null)}
          onConfirm={() => {
            const targets: ('price' | 'binding')[] = [];
            if (refreshTargetPrice) targets.push('price');
            if (refreshTargetBinding) targets.push('binding');
            if (!targets.length) return;
            const targetTask = dataRefreshDialogTask;
            setDataRefreshDialogTask(null);
            void runInlinePriceRefresh(targetTask, targets);
          }}
        />
      )}

      <WorkbenchToast toast={toast} onDismiss={() => setToast(null)} />
    </div>
  );
}
