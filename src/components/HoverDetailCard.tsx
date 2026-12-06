import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';

export interface HoverDetailCardProps {
  title: string;
  badge?: string;
  badgeTone?: 'primary' | 'month' | 'snapshot' | 'neutral';
  body?: React.ReactNode;
  disabled?: boolean;
  delayMs?: number;
  maxWidth?: number;
  className?: string;
  children: React.ReactNode;
}

interface TipPosition {
  top: number;
  left: number;
  placement: 'top' | 'bottom';
  arrowOffset: number;
  ready: boolean;
}

export function HoverDetailCard({
  title,
  badge,
  badgeTone = 'primary',
  body,
  disabled = false,
  delayMs = 280,
  maxWidth = 310,
  className = '',
  children,
}: HoverDetailCardProps) {
  const triggerRef = useRef<HTMLDivElement | null>(null);
  const tipRef = useRef<HTMLDivElement | null>(null);
  const timerRef = useRef<number | null>(null);
  const [open, setOpen] = useState(false);
  const [pos, setPos] = useState<TipPosition>({
    top: 0,
    left: 0,
    placement: 'top',
    arrowOffset: 0,
    ready: false,
  });

  const clearTimer = useCallback(() => {
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
      timerRef.current = null;
    }
  }, []);

  const hideNow = useCallback(() => {
    clearTimer();
    setOpen(false);
  }, [clearTimer]);

  const scheduleOpen = useCallback(() => {
    if (disabled || (!body && !badge)) return;
    clearTimer();
    timerRef.current = window.setTimeout(() => {
      timerRef.current = null;
      setOpen(true);
    }, delayMs);
  }, [disabled, body, badge, clearTimer, delayMs]);

  useEffect(() => {
    return () => clearTimer();
  }, [clearTimer]);

  const updatePosition = useCallback(() => {
    const triggerEl = triggerRef.current;
    const tipEl = tipRef.current;
    if (!triggerEl || !tipEl) return;

    const rect = triggerEl.getBoundingClientRect();
    const tipRect = tipEl.getBoundingClientRect();
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const margin = 12;
    const gap = 10;

    // 优先上方弹出；若上方空间不足且下方空间更大，则自动翻转至下方
    const spaceAbove = rect.top - margin;
    const spaceBelow = vh - rect.bottom - margin;
    const placement: 'top' | 'bottom' =
      spaceAbove >= tipRect.height + gap || spaceAbove >= spaceBelow ? 'top' : 'bottom';

    const rawTop = placement === 'top' ? rect.top - tipRect.height - gap : rect.bottom + gap;
    const top = Math.max(margin, Math.min(vh - tipRect.height - margin, rawTop));

    const triggerCenterX = rect.left + rect.width / 2;
    const rawLeft = triggerCenterX - tipRect.width / 2;
    const left = Math.max(margin, Math.min(vw - tipRect.width - margin, rawLeft));
    const arrowOffset = Math.max(14, Math.min(tipRect.width - 14, triggerCenterX - left));

    setPos({ top, left, placement, arrowOffset, ready: true });
  }, []);

  useLayoutEffect(() => {
    if (!open) {
      setPos(prev => (prev.ready ? { ...prev, ready: false } : prev));
      return;
    }
    updatePosition();
    const onScrollOrResize = () => hideNow();
    window.addEventListener('scroll', onScrollOrResize, true);
    window.addEventListener('resize', onScrollOrResize);
    return () => {
      window.removeEventListener('scroll', onScrollOrResize, true);
      window.removeEventListener('resize', onScrollOrResize);
    };
  }, [open, updatePosition, hideNow]);

  return (
    <div
      ref={triggerRef}
      className={`wbx-hover-host${className ? ` ${className}` : ''}`}
      onMouseEnter={scheduleOpen}
      onMouseLeave={hideNow}
      onMouseDown={hideNow}
    >
      {children}
      {open &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            ref={tipRef}
            role="tooltip"
            className={`wbx-portal-tip is-${pos.placement}${pos.ready ? ' is-ready' : ''}`}
            style={{
              top: `${pos.top}px`,
              left: `${pos.left}px`,
              maxWidth: `${maxWidth}px`,
              ['--wbx-tip-arrow-x' as string]: `${pos.arrowOffset}px`,
            }}
          >
            <div className="wbx-portal-tip__head">
              <span className="wbx-portal-tip__title">{title}</span>
              {badge && (
                <span className={`wbx-portal-tip__badge is-${badgeTone}`}>{badge}</span>
              )}
            </div>
            {body && <div className="wbx-portal-tip__body">{body}</div>}
          </div>,
          document.body,
        )}
    </div>
  );
}
