import React, { useEffect, useRef, useState } from 'react';
import {
  AlertTriangle,
  ArrowUpRight,
  CheckCircle2,
  Download,
  FolderOpen,
  KeyRound,
  Loader2,
  RefreshCw,
  ShieldCheck,
  X,
  XCircle,
} from 'lucide-react';
import type { TaskStatusAlert } from '../lib/taskWorkflow';

export interface InlineAuthActionResult {
  ok: boolean;
  message?: string;
}

interface TaskStatusNotifierProps {
  alerts: TaskStatusAlert[];
  onDismiss: (key: string) => void;
  onOpenTask: (alert: TaskStatusAlert) => void;
  onDownloadResult?: (alert: TaskStatusAlert) => void;
  onOpenDirectory: (alert: TaskStatusAlert) => void;
  onOpenAuth: (system: string) => void;
  onVerifyInlineAuth?: (alert: TaskStatusAlert, code: string) => Promise<InlineAuthActionResult>;
  onResendInlineAuth?: (alert: TaskStatusAlert) => Promise<InlineAuthActionResult>;
}

function TaskAlertCard({
  alert,
  onDismiss,
  onOpenTask,
  onDownloadResult,
  onOpenDirectory,
  onOpenAuth,
  onVerifyInlineAuth,
  onResendInlineAuth,
}: {
  alert: TaskStatusAlert;
  onDismiss: (key: string) => void;
  onOpenTask: (alert: TaskStatusAlert) => void;
  onDownloadResult?: (alert: TaskStatusAlert) => void;
  onOpenDirectory: (alert: TaskStatusAlert) => void;
  onOpenAuth: (system: string) => void;
  onVerifyInlineAuth?: (alert: TaskStatusAlert, code: string) => Promise<InlineAuthActionResult>;
  onResendInlineAuth?: (alert: TaskStatusAlert) => Promise<InlineAuthActionResult>;
}) {
  const [hovered, setHovered] = useState(false);
  const [code, setCode] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [resending, setResending] = useState(false);
  const [feedback, setFeedback] = useState<{ type: 'info' | 'error'; text: string } | null>(null);
  const [countdown, setCountdown] = useState(alert.inlineAuth?.retryAfter ?? 0);
  const codeInputRef = useRef<HTMLInputElement>(null);

  const inlineAuth = alert.inlineAuth;

  useEffect(() => {
    setCountdown(inlineAuth?.retryAfter ?? 0);
  }, [inlineAuth?.retryAfter, inlineAuth?.challengeId, inlineAuth?.stage]);

  useEffect(() => {
    if (countdown <= 0) return;
    const timer = window.setInterval(() => {
      setCountdown(prev => (prev > 1 ? prev - 1 : 0));
    }, 1000);
    return () => window.clearInterval(timer);
  }, [countdown > 0]);

  useEffect(() => {
    if (!inlineAuth) return;
    if (inlineAuth.stage === 'sms_sent' || inlineAuth.canVerify) {
      const timer = window.setTimeout(() => {
        codeInputRef.current?.focus();
      }, 80);
      return () => window.clearTimeout(timer);
    }
  }, [inlineAuth?.challengeId, inlineAuth?.stage]);

  // Auto-dismiss completed cards after 10s unless hovered; keep blocked/error alerts until acted on or dismissed.
  useEffect(() => {
    if (alert.kind !== 'completed' || hovered) return;
    const timer = setTimeout(() => onDismiss(alert.key), 10000);
    return () => clearTimeout(timer);
  }, [alert.key, alert.kind, hovered, onDismiss]);

  const isCompleted = alert.kind === 'completed';
  const isAuthWait = alert.status === 'waiting_login';
  const isManualOrPartial = alert.status === 'waiting_manual' || alert.status === 'partial';
  const tone = isCompleted ? 'success' : isAuthWait || isManualOrPartial ? 'warn' : 'error';

  const heading = isCompleted
    ? '任务已完成'
    : inlineAuth
      ? '导出安全验证'
      : isAuthWait
        ? '需要登录验证'
        : alert.status === 'waiting_manual'
          ? '任务等待确认'
          : alert.status === 'partial'
            ? '部分完成，存在异常'
            : '任务执行失败';

  const handleSubmitCode = async (event?: React.FormEvent) => {
    if (event) event.preventDefault();
    if (!inlineAuth || !onVerifyInlineAuth || submitting) return;
    const trimmed = code.replace(/\D/g, '').slice(0, 6);
    if (trimmed.length !== 6) {
      setFeedback({ type: 'error', text: '请输入 6 位数字验证码' });
      codeInputRef.current?.focus();
      return;
    }
    setSubmitting(true);
    setFeedback(null);
    try {
      const res = await onVerifyInlineAuth(alert, trimmed);
      if (res.ok) {
        setCode('');
        setFeedback({ type: 'info', text: res.message || '验证码已提交，正在恢复导出…' });
      } else {
        setCode('');
        setFeedback({ type: 'error', text: res.message || '验证码校验失败，请重试' });
        window.setTimeout(() => codeInputRef.current?.focus(), 60);
      }
    } catch (error) {
      setFeedback({
        type: 'error',
        text: error instanceof Error ? error.message : '提交验证码失败，请重试',
      });
    } finally {
      setSubmitting(false);
    }
  };

  const handleResendCode = async () => {
    if (!inlineAuth || !onResendInlineAuth || resending || submitting) return;
    setResending(true);
    setFeedback(null);
    try {
      const res = await onResendInlineAuth(alert);
      setFeedback({
        type: res.ok ? 'info' : 'error',
        text: res.message || (res.ok ? '验证码已重新发送，请注意查收' : '重发验证码失败'),
      });
      if (res.ok) {
        window.setTimeout(() => codeInputRef.current?.focus(), 60);
      }
    } catch (error) {
      setFeedback({
        type: 'error',
        text: error instanceof Error ? error.message : '重发验证码失败',
      });
    } finally {
      setResending(false);
    }
  };

  const canVerifyNow =
    !!inlineAuth &&
    !submitting &&
    code.length === 6 &&
    inlineAuth.stage !== 'verifying' &&
    (inlineAuth.canVerify !== false);
  const canResendNow =
    !!inlineAuth &&
    !resending &&
    !submitting &&
    countdown <= 0 &&
    inlineAuth.stage !== 'sending' &&
    inlineAuth.stage !== 'verifying' &&
    inlineAuth.canSend !== false;

  return (
    <article
      className={`wbx-task-alert is-${tone}${inlineAuth ? ' has-inline-auth' : ''}`}
      role={isCompleted ? 'status' : 'alert'}
      onMouseEnter={() => setHovered(true)}
      onMouseLeave={() => setHovered(false)}
    >
      <div className="wbx-task-alert__head">
        <span className="wbx-task-alert__badge">
          {isCompleted ? (
            <CheckCircle2 size={14} aria-hidden="true" />
          ) : inlineAuth ? (
            <ShieldCheck size={14} aria-hidden="true" />
          ) : tone === 'warn' ? (
            <AlertTriangle size={14} aria-hidden="true" />
          ) : (
            <XCircle size={14} aria-hidden="true" />
          )}
          <span>{heading}</span>
        </span>
        <button
          type="button"
          className="wbx-task-alert__close"
          aria-label="关闭任务通知"
          onClick={() => onDismiss(alert.key)}
        >
          <X size={13} />
        </button>
      </div>

      <div className="wbx-task-alert__title-row">
        <p className="wbx-task-alert__title" title={alert.title}>
          {alert.title}
        </p>
        {inlineAuth?.phoneMask && (
          <span className="wbx-task-alert__phone">{inlineAuth.phoneMask}</span>
        )}
      </div>
      <p className="wbx-task-alert__sub">{alert.subtitle}</p>

      {inlineAuth ? (
        <form className="wbx-task-alert__inline-auth" onSubmit={event => void handleSubmitCode(event)}>
          <div className="wbx-task-alert__code-row">
            <input
              ref={codeInputRef}
              type="text"
              inputMode="numeric"
              autoComplete="one-time-code"
              maxLength={6}
              value={code}
              disabled={submitting || inlineAuth.stage === 'verifying'}
              placeholder="输入 6 位短信验证码"
              aria-label="风神导出安全验证码"
              className="wbx-task-alert__code-input"
              onChange={event => {
                const digits = event.target.value.replace(/\D/g, '').slice(0, 6);
                setCode(digits);
                if (feedback?.type === 'error') setFeedback(null);
              }}
            />
            <button
              type="submit"
              className="wbx-task-alert__btn is-primary is-submit"
              disabled={!canVerifyNow}
            >
              {submitting || inlineAuth.stage === 'verifying' ? (
                <>
                  <Loader2 size={12.5} className="animate-spin" aria-hidden="true" />
                  <span>校验中</span>
                </>
              ) : (
                <>
                  <KeyRound size={12.5} aria-hidden="true" />
                  <span>确认验证</span>
                </>
              )}
            </button>
          </div>
          {feedback && (
            <p className={`wbx-task-alert__feedback is-${feedback.type}`}>{feedback.text}</p>
          )}
          <div className="wbx-task-alert__actions is-inline-footer">
            {onResendInlineAuth && (
              <button
                type="button"
                className="wbx-task-alert__btn"
                disabled={!canResendNow}
                onClick={() => void handleResendCode()}
              >
                <RefreshCw size={12} className={resending ? 'animate-spin' : ''} aria-hidden="true" />
                <span>
                  {resending || inlineAuth.stage === 'sending'
                    ? '发送中…'
                    : countdown > 0
                      ? `${countdown}s 后重发`
                      : '重新发送'}
                </span>
              </button>
            )}
            <button
              type="button"
              className="wbx-task-alert__btn"
              onClick={() => onOpenTask(alert)}
            >
              <span>查看任务</span>
              <ArrowUpRight size={12.5} aria-hidden="true" />
            </button>
          </div>
        </form>
      ) : isCompleted ? (
        <div className="wbx-task-alert__actions">
          {onDownloadResult && (
            <button
              type="button"
              className="wbx-task-alert__btn is-primary"
              onClick={() => {
                onDismiss(alert.key);
                onDownloadResult(alert);
              }}
            >
              <Download size={12.5} aria-hidden="true" />
              <span>下载</span>
            </button>
          )}
          <button
            type="button"
            className="wbx-task-alert__btn"
            onClick={() => {
              onDismiss(alert.key);
              onOpenDirectory(alert);
            }}
          >
            <FolderOpen size={12.5} aria-hidden="true" />
            <span>打开目录</span>
          </button>
        </div>
      ) : (
        <div className="wbx-task-alert__actions">
          {alert.needsAuth && (
            <button
              type="button"
              className="wbx-task-alert__btn is-primary"
              onClick={() => {
                onDismiss(alert.key);
                onOpenAuth(alert.primarySystem);
              }}
            >
              <KeyRound size={12.5} aria-hidden="true" />
              <span>去验证</span>
            </button>
          )}
          {alert.canOpenDir && (
            <button
              type="button"
              className="wbx-task-alert__btn is-primary"
              onClick={() => {
                onDismiss(alert.key);
                onOpenDirectory(alert);
              }}
            >
              <FolderOpen size={12.5} aria-hidden="true" />
              <span>打开目录</span>
            </button>
          )}
          <button
            type="button"
            className={`wbx-task-alert__btn${!alert.needsAuth && !alert.canOpenDir ? ' is-primary' : ''}`}
            onClick={() => {
              onDismiss(alert.key);
              onOpenTask(alert);
            }}
          >
            <span>查看处理</span>
            <ArrowUpRight size={12.5} aria-hidden="true" />
          </button>
        </div>
      )}
    </article>
  );
}

export function TaskStatusNotifier({
  alerts,
  onDismiss,
  onOpenTask,
  onDownloadResult,
  onOpenDirectory,
  onOpenAuth,
  onVerifyInlineAuth,
  onResendInlineAuth,
}: TaskStatusNotifierProps) {
  if (!alerts.length) return null;

  return (
    <aside
      className="wbx-task-notifier"
      aria-label="后台任务完成与异常通知"
      aria-live="polite"
    >
      {alerts.slice(0, 4).map(alert => (
        <TaskAlertCard
          key={alert.key}
          alert={alert}
          onDismiss={onDismiss}
          onOpenTask={onOpenTask}
          onDownloadResult={onDownloadResult}
          onOpenDirectory={onOpenDirectory}
          onOpenAuth={onOpenAuth}
          onVerifyInlineAuth={onVerifyInlineAuth}
          onResendInlineAuth={onResendInlineAuth}
        />
      ))}
    </aside>
  );
}
