import React, { useState } from 'react';
import {
  Eye,
  EyeOff,
  Lock,
  User,
} from 'lucide-react';
import { BrandLogo } from './BrandLogo';
import {
  loginWorkspaceAccount,
  type WorkspaceSessionState,
} from '../lib/workspaceAuth';

interface AuthPortalProps {
  session: WorkspaceSessionState;
  onAuthenticated: (nextSession: WorkspaceSessionState) => void;
  onRefreshSession?: () => Promise<void>;
}

const INPUT_CLASS =
  'w-full h-11 rounded-xl border border-[var(--wbx-border-strong)] bg-[var(--wbx-input-bg)] px-3.5 text-[13.5px] text-[var(--wbx-text)] placeholder:text-[var(--wbx-text-subtle)] transition duration-150 focus:outline-none focus-visible:outline-none focus:border-[var(--wbx-primary)] focus:ring-3 focus:ring-[var(--wbx-primary-soft)]';

export function AuthLoadingSplash() {
  return (
    <div className="min-h-screen flex items-center justify-center px-4 py-10">
      <div className="w-full max-w-[340px] rounded-[22px] bg-[var(--wbx-surface)] border border-[var(--wbx-border)] shadow-[var(--wbx-shadow-md)] px-7 py-8 flex flex-col items-center text-center gap-4">
        <BrandLogo collapsed={false} surface="page" />
        <div className="w-36 h-1.5 rounded-full bg-[var(--wbx-surface-muted)] overflow-hidden" aria-hidden="true">
          <div className="h-full w-1/2 rounded-full bg-[var(--wbx-primary-solid)] animate-pulse" />
        </div>
        <p className="text-xs text-[var(--wbx-text-muted)]">正在连接工作空间…</p>
      </div>
    </div>
  );
}

interface PasswordFieldProps {
  id: string;
  label: string;
  required?: boolean;
  minLength?: number;
  maxLength?: number;
  value: string;
  onChange: (value: string) => void;
  placeholder: string;
  autoComplete?: string;
  withIcon?: boolean;
}

function PasswordField({
  id,
  label,
  required,
  minLength,
  maxLength = 128,
  value,
  onChange,
  placeholder,
  autoComplete,
  withIcon = false,
}: PasswordFieldProps) {
  const [visible, setVisible] = useState(false);
  return (
    <div>
      <label htmlFor={id} className="block text-[12px] font-medium text-[var(--wbx-text-secondary)] mb-1.5">
        {label}
      </label>
      <div className="relative">
        {withIcon && (
          <Lock className="w-4 h-4 text-[var(--wbx-text-subtle)] absolute left-3.5 top-1/2 -translate-y-1/2 pointer-events-none" />
        )}
        <input
          id={id}
          type={visible ? 'text' : 'password'}
          required={required}
          minLength={minLength}
          maxLength={maxLength}
          data-custom-focus="true"
          value={value}
          autoComplete={autoComplete}
          onChange={e => onChange(e.target.value)}
          placeholder={placeholder}
          className={`${INPUT_CLASS} ${withIcon ? 'pl-10' : ''} pr-10`}
        />
        <button
          type="button"
          onClick={() => setVisible(v => !v)}
          aria-label={visible ? '隐藏密码' : '显示密码'}
          className="absolute right-2 top-1/2 -translate-y-1/2 w-7 h-7 rounded-lg inline-flex items-center justify-center text-[var(--wbx-text-subtle)] hover:text-[var(--wbx-text)] hover:bg-[var(--wbx-surface-hover)] transition cursor-pointer focus:outline-none focus-visible:ring-2 focus-visible:ring-[var(--wbx-primary-border)]"
        >
          {visible ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
        </button>
      </div>
    </div>
  );
}

export function AuthPortal({ onAuthenticated }: AuthPortalProps) {
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  const handleLogin = async (e: React.FormEvent) => {
    e.preventDefault();
    setError('');
    setBusy(true);
    try {
      const next = await loginWorkspaceAccount({
        username: username.trim(),
        password,
      });
      onAuthenticated(next);
    } catch (err) {
      setError(err instanceof Error ? err.message : '登录失败，请检查账号与密码');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="min-h-screen flex items-center justify-center px-4 py-10 text-[var(--wbx-text)]">
      <main className="w-full max-w-[404px]">
        <div className="rounded-[24px] bg-[var(--wbx-surface)] border border-[var(--wbx-border)] shadow-[var(--wbx-shadow-pop)] px-7 py-8 sm:px-8 sm:py-9">
          {/* 居中精致品牌标头 */}
          <div className="flex flex-col items-center text-center mb-7">
            <BrandLogo collapsed={false} surface="page" />
            <p className="mt-2.5 text-[12px] text-[var(--wbx-text-muted)]">
              请使用系统管理员分配的账号登录工作空间
            </p>
          </div>

          <div>
            <form onSubmit={handleLogin} className="space-y-4">
              <div>
                <label htmlFor="login-username" className="block text-[12px] font-medium text-[var(--wbx-text-secondary)] mb-1.5">
                  账号
                </label>
                <div className="relative">
                  <User className="w-4 h-4 text-[var(--wbx-text-subtle)] absolute left-3.5 top-1/2 -translate-y-1/2 pointer-events-none" />
                  <input
                    id="login-username"
                    type="text"
                    required
                    autoFocus
                    data-custom-focus="true"
                    autoComplete="username"
                    value={username}
                    onChange={e => setUsername(e.target.value)}
                    placeholder="请输入用户姓名或账号"
                    className={`${INPUT_CLASS} pl-10`}
                  />
                </div>
              </div>

              <PasswordField
                id="login-password"
                label="密码"
                required
                value={password}
                onChange={setPassword}
                placeholder="请输入密码"
                autoComplete="current-password"
                withIcon
              />

              {error && (
                <div
                  role="alert"
                  className="rounded-xl bg-[var(--wbx-danger-soft)] border border-[var(--wbx-danger-border)] px-3.5 py-2.5 text-xs text-[var(--wbx-danger)]"
                >
                  {error}
                </div>
              )}

              <button
                type="submit"
                disabled={busy}
                className="w-full h-11 mt-1 rounded-xl bg-[var(--wbx-primary-solid)] hover:bg-[var(--wbx-primary-solid-hover)] active:scale-[0.99] disabled:opacity-55 text-white text-[14px] font-semibold shadow-[var(--wbx-primary-shadow)] transition duration-150 cursor-pointer"
              >
                {busy ? '登录中…' : '登录'}
              </button>
            </form>

            <p className="mt-6 pt-4 border-t border-[var(--wbx-border)] text-center text-[11.5px] text-[var(--wbx-text-subtle)]">
              账号由系统管理员统一创建开通
            </p>
          </div>
        </div>
      </main>
    </div>
  );
}
