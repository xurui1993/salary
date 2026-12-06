import React from 'react';
import { SIDEBAR_BRAND, SIDEBAR_BRAND_HINT } from '../lib/appMeta';

export interface BrandLogoProps {
  collapsed?: boolean;
  onClick?: () => void;
  surface?: 'sidebar' | 'page';
}

/**
 * 系统原生简约标识 —— 精密账表与汇聚流线单色线框徽标
 * 侧栏模式跟随 --wbx-logo-* / --wbx-sidebar-* 令牌，页面卡片模式跟随 --wbx-text / --wbx-primary 令牌。
 */
export function BrandLogo({ collapsed = false, onClick, surface = 'sidebar' }: BrandLogoProps) {
  const isPage = surface === 'page';
  const fillBg = isPage ? 'var(--wbx-surface-subtle)' : 'var(--wbx-logo-bg)';
  const strokeBorder = isPage ? 'var(--wbx-border-strong)' : 'var(--wbx-logo-border)';
  const strokeInk = isPage ? 'var(--wbx-text)' : 'var(--wbx-logo-ink)';
  const strokeAccent = isPage ? 'var(--wbx-primary)' : 'var(--wbx-logo-accent)';
  const strokeMuted = isPage ? 'var(--wbx-text-muted)' : 'var(--wbx-logo-muted)';

  return (
    <button
      type="button"
      className={`wbx-brand-logo${collapsed ? ' is-collapsed' : ''}${isPage ? ' is-page-surface' : ''}`}
      onClick={onClick}
      title={`${SIDEBAR_BRAND} · ${SIDEBAR_BRAND_HINT}`}
      aria-label={SIDEBAR_BRAND}
    >
      <span className="wbx-brand-logo__mark" aria-hidden="true">
        <svg
          width="30"
          height="30"
          viewBox="0 0 30 30"
          fill="none"
          xmlns="http://www.w3.org/2000/svg"
          className="wbx-brand-logo__svg"
        >
          <rect
            x="1"
            y="1"
            width="28"
            height="28"
            rx="7.5"
            fill={fillBg}
            stroke={strokeBorder}
            strokeWidth="1.2"
          />
          <rect
            x="6.5"
            y="7.5"
            width="7"
            height="6.5"
            rx="1.6"
            stroke={strokeInk}
            strokeWidth="1.5"
          />
          <rect
            x="16.5"
            y="7.5"
            width="7"
            height="6.5"
            rx="1.6"
            stroke={strokeAccent}
            strokeWidth="1.5"
          />
          <rect
            x="6.5"
            y="16.5"
            width="7"
            height="6"
            rx="1.6"
            stroke={strokeMuted}
            strokeWidth="1.5"
          />
          <path
            d="M16.5 19.5H23.5M20 16.5V22.5"
            stroke={strokeAccent}
            strokeWidth="1.6"
            strokeLinecap="round"
          />
        </svg>
      </span>
      {!collapsed && (
        <span className="wbx-brand-logo__wordmark">
          <strong
            className="wbx-brand-logo__title"
            style={isPage ? { color: 'var(--wbx-text)' } : undefined}
          >
            {SIDEBAR_BRAND}
          </strong>
          <small
            className="wbx-brand-logo__sub"
            style={isPage ? { color: 'var(--wbx-text-muted)' } : undefined}
          >
            {SIDEBAR_BRAND_HINT}
          </small>
        </span>
      )}
    </button>
  );
}
