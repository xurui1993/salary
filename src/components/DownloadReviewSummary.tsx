import React, { useState } from 'react';
import { AlertTriangle, Check, CheckCircle2, ClipboardCheck, Copy } from 'lucide-react';

export interface DownloadReviewMetric {
  key: string;
  label: string;
  value: string | number;
  unit?: string;
  tone?: 'default' | 'ok' | 'warn' | 'danger';
  note?: string;
}

export interface DownloadReviewTable {
  key: string;
  title: string;
  description?: string;
  columns: string[];
  rows: (string | number | null)[][];
  empty_text?: string;
}

export interface DownloadReviewSummaryData {
  version: number;
  kind: string;
  title: string;
  status: 'ok' | 'warning' | string;
  period?: { start?: string; end?: string };
  metrics: DownloadReviewMetric[];
  tables: DownloadReviewTable[];
  notes?: string[];
}

export function DownloadReviewSummary({
  review,
}: {
  review?: DownloadReviewSummaryData | null;
}) {
  const [copiedKey, setCopiedKey] = useState('');

  if (!review) {
    return (
      <div className="tc-drawer__empty">
        暂无复核摘要（任务完成后将自动按下载项业务口径生成数据完整性与指标核对摘要）。
      </div>
    );
  }

  const isWarning = review.status === 'warning';
  const metrics = Array.isArray(review.metrics) ? review.metrics : [];
  const tables = Array.isArray(review.tables) ? review.tables : [];
  const notes = Array.isArray(review.notes) ? review.notes : [];

  const copyTableText = async (table: DownloadReviewTable) => {
    const header = table.columns.join('\t');
    const body = table.rows.map(row => row.map(cell => (cell == null ? '' : String(cell))).join('\t')).join('\n');
    const text = `${header}\n${body}`;
    try {
      await navigator.clipboard.writeText(text);
      setCopiedKey(table.key);
      window.setTimeout(() => setCopiedKey(prev => (prev === table.key ? '' : prev)), 1800);
    } catch {
      // ignore clipboard errors
    }
  };

  return (
    <div className="space-y-3 text-xs">
      {/* 1. 复核结论与状态提示条 */}
      <div
        className={`rounded-lg border px-3 py-2.5 ${
          isWarning
            ? 'border-amber-200 bg-amber-50/80 text-amber-900'
            : 'border-emerald-200 bg-emerald-50/70 text-emerald-900'
        }`}
      >
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-1.5 font-semibold">
            {isWarning ? (
              <AlertTriangle size={14} className="shrink-0 text-amber-600" aria-hidden="true" />
            ) : (
              <CheckCircle2 size={14} className="shrink-0 text-emerald-600" aria-hidden="true" />
            )}
            <span>{review.title || '下载任务复核摘要'}</span>
          </div>
          {review.period?.start && review.period?.end && (
            <span className="tabular-nums text-[11px] opacity-80">
              {review.period.start} ~ {review.period.end}
            </span>
          )}
        </div>
        {notes.length > 0 && (
          <ul className="mt-1.5 space-y-0.5 text-[11.5px] leading-relaxed">
            {notes.map((note, idx) => (
              <li key={idx}>• {note}</li>
            ))}
          </ul>
        )}
      </div>

      {/* 2. 核心指标卡网格（复刻兼职核算复核摘要卡片布局） */}
      {metrics.length > 0 && (
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
          {metrics.map(metric => {
            const valTone =
              metric.tone === 'danger'
                ? 'text-rose-600'
                : metric.tone === 'warn'
                  ? 'text-amber-600'
                  : metric.tone === 'ok'
                    ? 'text-emerald-700'
                    : 'text-[var(--wbx-text)]';
            return (
              <div
                key={metric.key}
                className="rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface)] px-3 py-2"
              >
                <div className="text-[11px] text-[var(--wbx-text-muted)]">{metric.label}</div>
                <div className={`mt-0.5 flex items-baseline gap-1 text-[15px] font-semibold tabular-nums ${valTone}`}>
                  <span>{metric.value}</span>
                  {metric.unit && (
                    <span className="text-[11px] font-normal text-[var(--wbx-text-subtle)]">{metric.unit}</span>
                  )}
                </div>
                {metric.note && (
                  <div className="mt-0.5 truncate text-[10.5px] text-[var(--wbx-text-subtle)]" title={metric.note}>
                    {metric.note}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      {/* 3. 动态业务明细表（站点缺日明细 / 异常附件溯源 / 分项明细） */}
      {tables.map(table => (
        <div
          key={table.key}
          className="overflow-hidden rounded-lg border border-[var(--wbx-border)] bg-[var(--wbx-surface)]"
        >
          <div className="flex items-center justify-between gap-2 border-b border-[var(--wbx-border)] bg-[var(--wbx-surface-muted)] px-3 py-2">
            <div className="min-w-0">
              <div className="flex items-center gap-1.5 font-semibold text-[var(--wbx-text)]">
                <ClipboardCheck size={13} className="shrink-0 text-[var(--wbx-primary)]" aria-hidden="true" />
                <span>{table.title}</span>
                <span className="rounded-full bg-[var(--wbx-surface)] px-1.5 py-0.2 text-[10.5px] font-medium tabular-nums text-[var(--wbx-text-muted)]">
                  {table.rows.length} 条
                </span>
              </div>
              {table.description && (
                <p className="mt-0.5 text-[11px] text-[var(--wbx-text-subtle)]">{table.description}</p>
              )}
            </div>
            {table.rows.length > 0 && (
              <button
                type="button"
                className="wbx-btn wbx-btn--sm shrink-0"
                onClick={() => void copyTableText(table)}
              >
                {copiedKey === table.key ? (
                  <>
                    <Check size={12} aria-hidden="true" />
                    <span>已复制</span>
                  </>
                ) : (
                  <>
                    <Copy size={12} aria-hidden="true" />
                    <span>复制明细</span>
                  </>
                )}
              </button>
            )}
          </div>
          {table.rows.length > 0 ? (
            <div className="max-h-72 overflow-auto">
              <table className="w-full border-collapse text-left text-[11.5px]">
                <thead className="sticky top-0 bg-[var(--wbx-surface-muted)] text-[11px] text-[var(--wbx-text-muted)]">
                  <tr>
                    {table.columns.map((col, idx) => (
                      <th
                        key={idx}
                        className="whitespace-nowrap border-b border-[var(--wbx-border)] px-2.5 py-1.5 font-medium"
                      >
                        {col}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody className="divide-y divide-[var(--wbx-border)]">
                  {table.rows.map((row, rIdx) => (
                    <tr key={rIdx} className="hover:bg-[var(--wbx-surface-muted)]/60">
                      {row.map((cell, cIdx) => (
                        <td
                          key={cIdx}
                          className={`px-2.5 py-1.5 align-top ${cIdx === 0 || cIdx === 2 || cIdx === 3 ? 'whitespace-nowrap tabular-nums' : ''}`}
                        >
                          {cell == null || cell === '' ? '—' : String(cell)}
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <div className="px-3 py-4 text-center text-[11.5px] text-[var(--wbx-text-subtle)]">
              {table.empty_text || '暂无异常明细'}
            </div>
          )}
        </div>
      ))}
    </div>
  );
}
