import React, { useRef, useState } from 'react';
import {
  AlertCircle,
  CheckCircle2,
  FileSpreadsheet,
  KeyRound,
  Loader2,
  RefreshCw,
  Scissors,
  UploadCloud,
  X,
} from 'lucide-react';
import type { PayrollQueueTask } from '../lib/payrollQueue';

export type PayrollPostActionMode = 'refresh-price' | 'exclude-problems';

interface PostActionLog {
  text: string;
  level?: string;
}

interface PayrollPostActionModalProps {
  task: PayrollQueueTask | null;
  mode: PayrollPostActionMode | null;
  apiFetch: (url: string, init?: RequestInit) => Promise<Response>;
  onClose: () => void;
  onCompleted: (message: string) => void;
}

function fileToBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const result = typeof reader.result === 'string' ? reader.result : '';
      const idx = result.indexOf(',');
      resolve(idx >= 0 ? result.slice(idx + 1) : result);
    };
    reader.onerror = () => reject(new Error('读取附件失败，请重试'));
    reader.readAsDataURL(file);
  });
}

export function PayrollPostActionModal({
  task,
  mode,
  apiFetch,
  onClose,
  onCompleted,
}: PayrollPostActionModalProps) {
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');
  const [needsLanorangeAuth, setNeedsLanorangeAuth] = useState(false);
  const [resultMsg, setResultMsg] = useState('');
  const [logs, setLogs] = useState<PostActionLog[]>([]);
  const fileInputRef = useRef<HTMLInputElement>(null);

  if (!task || !mode) return null;

  const isPriceRefresh = mode === 'refresh-price';
  const title = isPriceRefresh ? '兼职价格重刷' : '问题单剔除';
  const city = task.plan?.city || '当前城市';
  const periodLabel =
    task.plan?.start && task.plan?.end ? `${task.plan.start} 至 ${task.plan.end}` : '当前周期';
  const approvalLabel = (task.approval_code || '').trim() || task.template_name || task.id.slice(0, 6).toUpperCase();

  const handleRun = async () => {
    if (submitting) return;
    if (!isPriceRefresh && !selectedFile) {
      setError('请先选择业务提交的问题单剔除附件（Excel 文件）');
      return;
    }
    setSubmitting(true);
    setError('');
    setNeedsLanorangeAuth(false);
    setResultMsg('');
    setLogs([]);

    try {
      const endpoint = isPriceRefresh
        ? `/api/parttime/queue/${encodeURIComponent(task.id)}/refresh-price`
        : `/api/parttime/queue/${encodeURIComponent(task.id)}/exclude-problems`;

      let res: Response;
      if (isPriceRefresh) {
        res = await apiFetch(endpoint, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: '{}',
          signal: AbortSignal.timeout(180000),
        });
      } else {
        const formData = new FormData();
        formData.append('file', selectedFile!);
        res = await apiFetch(endpoint, {
          method: 'POST',
          body: formData,
          signal: AbortSignal.timeout(180000),
        });
      }
      const data = await res.json().catch(() => ({}));
      if (res.status === 401) {
        setNeedsLanorangeAuth(true);
        throw new Error(typeof data.detail === 'string' ? data.detail : '新蓝橙登录已失效，请先完成登录');
      }
      if (!res.ok) {
        throw new Error(
          typeof data.detail === 'string'
            ? data.detail
            : typeof data.message === 'string'
              ? data.message
              : `${title}执行失败`,
        );
      }
      const returnedLogs = Array.isArray(data.logs) ? (data.logs as PostActionLog[]) : [];
      setLogs(returnedLogs);
      const msg = String(data.message || `${title}已完成`);
      setResultMsg(msg);
      onCompleted(msg);
    } catch (err) {
      setError(err instanceof Error ? err.message : `${title}执行失败`);
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-[9960] flex items-center justify-center bg-black/45 p-4 backdrop-blur-[2px]"
      onMouseDown={e => {
        if (e.target === e.currentTarget && !submitting) onClose();
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label={title}
        className="w-full max-w-lg rounded-2xl border border-[var(--wbx-border)] bg-[var(--wbx-surface)] shadow-2xl overflow-hidden"
      >
        <div className="flex items-center justify-between border-b border-[var(--wbx-border)] px-5 py-3.5">
          <div className="flex items-center gap-2.5 min-w-0">
            <span className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-[var(--wbx-primary-soft)] text-[var(--wbx-primary)]">
              {isPriceRefresh ? <RefreshCw size={16} /> : <Scissors size={16} />}
            </span>
            <div className="min-w-0">
              <h3 className="text-sm font-semibold text-[var(--wbx-text)]">{title}</h3>
              <p className="truncate text-xs text-[var(--wbx-text-muted)]">
                {city} · {approvalLabel}
              </p>
            </div>
          </div>
          <button
            type="button"
            disabled={submitting}
            onClick={onClose}
            aria-label="关闭弹窗"
            className="rounded-lg p-1.5 text-[var(--wbx-text-muted)] hover:bg-[var(--wbx-surface-muted)]"
          >
            <X size={15} />
          </button>
        </div>

        <div className="space-y-4 p-5 text-xs">
          {isPriceRefresh ? (
            <>
              <p className="text-[var(--wbx-text-secondary)] leading-relaxed">
                将自动从新蓝橙拉取本批次最新兼职价格档案，仅更新「日单量」单价与「配送所得表」蓝橙单价/备注，变动单元格字体标红（不标记红色背景），原成品自动备份。
              </p>
              <div className="rounded-xl border border-[var(--wbx-primary)] bg-[var(--wbx-primary-soft)] p-3 text-left">
                <div className="font-semibold text-[var(--wbx-text)]">自动拉取新蓝橙最新价格档案</div>
                <div className="mt-1 text-[11px] text-[var(--wbx-text-muted)]">
                  拉取范围：{city} · {periodLabel}
                </div>
              </div>
            </>
          ) : (
            <p className="text-[var(--wbx-text-secondary)] leading-relaxed">
              上传业务提交的问题单剔除 Excel（每个子表名对应问题单类型，含运单id/号、是否剔除、剔除原因列）。系统将跨表匹配并回写工资表【问题单】子表、清零已剔除扣款金额，并归档生成【剔除源头】子表；原成品自动备份。
            </p>
          )}

          {!isPriceRefresh && (
            <div>
              <input
                ref={fileInputRef}
                type="file"
                accept=".xlsx,.xls"
                className="hidden"
                onChange={e => {
                  const f = e.target.files?.[0] || null;
                  setSelectedFile(f);
                  setError('');
                }}
              />
              <button
                type="button"
                disabled={submitting}
                onClick={() => fileInputRef.current?.click()}
                className="flex w-full items-center justify-center gap-2 rounded-xl border border-dashed border-[var(--wbx-border-strong)] bg-[var(--wbx-surface-subtle)] px-4 py-5 text-[var(--wbx-text-secondary)] hover:border-[var(--wbx-primary)] hover:text-[var(--wbx-primary)] transition-colors"
              >
                {selectedFile ? (
                  <>
                    <FileSpreadsheet size={16} />
                    <span className="font-medium text-[var(--wbx-text)]">{selectedFile.name}</span>
                  </>
                ) : (
                  <>
                    <UploadCloud size={16} />
                    <span>点击选择问题单剔除附件（.xlsx / .xls）</span>
                  </>
                )}
              </button>
            </div>
          )}

          {error && (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--wbx-danger-border)] bg-[var(--wbx-danger-soft)] px-3 py-2.5 text-[var(--wbx-danger)]">
              <span className="flex items-center gap-1.5">
                <AlertCircle size={14} />
                <span>{error}</span>
              </span>
              {needsLanorangeAuth && (
                <button
                  type="button"
                  className="wbx-btn wbx-btn--sm wbx-btn--primary"
                  onClick={() =>
                    window.dispatchEvent(new CustomEvent('workbench:connections', { detail: 'lanorange_mdr' }))
                  }
                >
                  <KeyRound size={12} />
                  <span>登录新蓝橙</span>
                </button>
              )}
            </div>
          )}

          {resultMsg && (
            <div className="flex items-start gap-2 rounded-xl border border-[var(--wbx-success-border)] bg-[var(--wbx-success-soft)] px-3 py-2.5 text-[var(--wbx-success)]">
              <CheckCircle2 size={14} className="mt-0.5 shrink-0" />
              <span>{resultMsg}</span>
            </div>
          )}

          {logs.length > 0 && (
            <div className="max-h-44 overflow-y-auto rounded-xl border border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)] p-2.5 font-mono text-[11px] leading-relaxed text-[var(--wbx-text-secondary)] space-y-1">
              {logs.map((entry, idx) => (
                <div
                  key={idx}
                  className={
                    entry.level === 'ERROR'
                      ? 'text-[var(--wbx-danger)]'
                      : entry.level === 'WARN'
                        ? 'text-[var(--wbx-warn)]'
                        : entry.level === 'SUCCESS'
                          ? 'text-[var(--wbx-success)]'
                          : ''
                  }
                >
                  {entry.text}
                </div>
              ))}
            </div>
          )}
        </div>

        <div className="flex items-center justify-end gap-2 border-t border-[var(--wbx-border)] px-5 py-3">
          <button type="button" className="wbx-btn wbx-btn--sm" disabled={submitting} onClick={onClose}>
            {resultMsg ? '关闭' : '取消'}
          </button>
          <button
            type="button"
            className="wbx-btn wbx-btn--sm wbx-btn--primary"
            disabled={submitting}
            onClick={() => void handleRun()}
          >
            {submitting ? (
              <>
                <Loader2 size={13} className="animate-spin" />
                <span>处理中…</span>
              </>
            ) : (
              <span>{isPriceRefresh ? '开始重刷单价' : '开始执行剔除'}</span>
            )}
          </button>
        </div>
      </div>
    </div>
  );
}
