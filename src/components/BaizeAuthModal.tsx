import React, { useCallback, useEffect, useRef, useState } from 'react';
import { UnifiedPlatformAuthModal, type PlatformModalStatus } from './UnifiedPlatformAuthModal';
import { SourceLoginPanel, type SourceDesktopState } from './SourceLoginPanel';
import { platformAuthRequest } from '../lib/platformAuthApi';
import { systemLabel } from '../lib/platformCatalog';

interface BaizeAuthModalProps {
  open: boolean;
  onClose: () => void;
  apiFetch: (url: string, init?: RequestInit) => Promise<Response>;
  onReady?: () => void;
}

const SOURCE = 'baize';
const POLL_MS = 2000;

/**
 * 商翼账号验证弹窗：右下角“去验证”与自动切换失败提示统一进入这里，
 * 内嵌统一认证界面完成登录，成功后自动关闭。
 */
export function BaizeAuthModal({ open, onClose, apiFetch, onReady }: BaizeAuthModalProps) {
  const [status, setStatus] = useState<PlatformModalStatus>({ state: 'checking' });
  const [pending, setPending] = useState(false);
  const [error, setError] = useState('');
  const statusRef = useRef<PlatformModalStatus>({});
  statusRef.current = status;

  const apply = useCallback((next: PlatformModalStatus) => {
    if (!next || typeof next !== 'object') return;
    setStatus(next);
    if (next.state === 'ready') {
      setError('');
      onReady?.();
      window.setTimeout(() => onClose(), 600);
    }
  }, [onClose, onReady]);

  useEffect(() => {
    if (!open) return;
    let disposed = false;
    let timer = 0;
    setError('');
    const poll = async () => {
      try {
        const next = await platformAuthRequest<PlatformModalStatus>(
          apiFetch, `/api/fengshen-downloads/platform-auth/${SOURCE}`, undefined, 10000);
        if (!disposed) apply(next);
      } catch (err) {
        if (!disposed) setError(err instanceof Error ? err.message : '商翼认证状态读取失败');
      }
      if (!disposed) timer = window.setTimeout(() => void poll(), POLL_MS);
    };
    void poll();
    return () => {
      disposed = true;
      window.clearTimeout(timer);
    };
  }, [open, apiFetch, apply]);

  const startLogin = async () => {
    setPending(true);
    setError('');
    try {
      const started = await platformAuthRequest<PlatformModalStatus>(
        apiFetch, `/api/fengshen-downloads/source-auth/${SOURCE}/start`, {});
      apply(started);
    } catch (err) {
      setError(err instanceof Error ? err.message : '商翼登录启动失败');
    } finally {
      setPending(false);
    }
  };

  const credentialAction = async (decision: 'save' | 'skip') => {
    setPending(true);
    try {
      const next = await platformAuthRequest<PlatformModalStatus>(
        apiFetch, `/api/fengshen-downloads/source-auth/${SOURCE}/credentials`, { decision });
      apply(next);
    } catch (err) {
      setError(err instanceof Error ? err.message : '商翼凭据处理失败');
    } finally {
      setPending(false);
    }
  };

  if (!open) return null;

  return (
    <UnifiedPlatformAuthModal
      sourceKey={SOURCE}
      displayName={systemLabel(SOURCE)}
      status={status}
      pending={pending}
      errorMessage={error}
      onClose={onClose}
      onStartLogin={() => void startLogin()}
      onCredentialAction={decision => void credentialAction(decision)}
    >
      {status.state === 'waiting_login' && status.session_id && !status.cancelling && (
        <SourceLoginPanel
          key={`${SOURCE}:${status.session_id}`}
          source={SOURCE}
          sessionId={status.session_id}
          desktop={status as unknown as SourceDesktopState}
          apiFetch={apiFetch as typeof fetch}
        />
      )}
    </UnifiedPlatformAuthModal>
  );
}