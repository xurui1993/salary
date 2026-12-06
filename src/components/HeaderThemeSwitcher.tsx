import React, { useEffect, useRef, useState } from 'react';
import { Check, Monitor, Moon, Palette, Sun } from 'lucide-react';
import {
  THEME_OPTIONS,
  getThemeMeta,
  type ResolvedTheme,
  type ThemePreference,
} from '../lib/theme';

export interface HeaderThemeSwitcherProps {
  preference: ThemePreference;
  resolvedTheme: ResolvedTheme;
  onSelect: (next: ThemePreference) => void;
}

export function HeaderThemeSwitcher({
  preference,
  resolvedTheme,
  onSelect,
}: HeaderThemeSwitcherProps) {
  const [open, setOpen] = useState(false);
  const wrapRef = useRef<HTMLDivElement>(null);
  const currentMeta = getThemeMeta(resolvedTheme);
  const isSystem = preference === 'system';

  useEffect(() => {
    if (!open) return;
    const onDocDown = (event: MouseEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(event.target as Node)) {
        setOpen(false);
      }
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setOpen(false);
    };
    document.addEventListener('mousedown', onDocDown);
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('mousedown', onDocDown);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [open]);

  return (
    <div ref={wrapRef} className="relative shrink-0">
      <button
        type="button"
        aria-label="切换外观主题"
        aria-haspopup="menu"
        aria-expanded={open}
        title={`外观主题：${currentMeta.label}${isSystem ? '（跟随系统）' : ''}`}
        onClick={() => setOpen(v => !v)}
        className="wbx-theme-trigger inline-flex items-center gap-1.5 h-8 rounded-[10px] border border-[var(--wbx-border-strong)] bg-[var(--wbx-surface)] hover:bg-[var(--wbx-surface-hover)] px-2.5 text-xs font-medium text-[var(--wbx-text)] transition duration-150 cursor-pointer whitespace-nowrap shrink-0"
      >
        <Palette className="w-3.5 h-3.5 text-[var(--wbx-primary)] shrink-0" aria-hidden="true" />
        <span className="hidden xl:inline">{currentMeta.label}</span>
        <span
          className="w-2 h-2 rounded-full shrink-0 border border-black/10 dark:border-white/20"
          style={{ backgroundColor: currentMeta.preview.accent }}
          aria-hidden="true"
        />
      </button>

      {open && (
        <div
          role="menu"
          aria-label="选择外观主题"
          className="wbx-theme-popover absolute right-0 mt-2 w-[312px] rounded-2xl border border-[var(--wbx-border-strong)] bg-[var(--wbx-surface-elevated)] shadow-[var(--wbx-shadow-pop)] p-3 z-50"
        >
          <div className="flex items-center justify-between gap-2 pb-2.5 mb-2.5 border-b border-[var(--wbx-border)]">
            <div className="flex items-center gap-1.5 min-w-0">
              <span className="text-[13px] font-semibold text-[var(--wbx-text)]">外观主题</span>
              <span className="text-[11px] text-[var(--wbx-text-muted)]">·</span>
              <span className="text-[11.5px] text-[var(--wbx-text-muted)] truncate">
                {currentMeta.label}
              </span>
            </div>
            <span className="inline-flex items-center gap-1 text-[11px] font-medium text-[var(--wbx-text-muted)] shrink-0">
              {currentMeta.mode === 'dark' ? (
                <>
                  <Moon className="w-3 h-3 text-[var(--wbx-primary)]" aria-hidden="true" />
                  <span>深色</span>
                </>
              ) : (
                <>
                  <Sun className="w-3 h-3 text-[var(--wbx-primary)]" aria-hidden="true" />
                  <span>浅色</span>
                </>
              )}
            </span>
          </div>

          <div className="grid grid-cols-2 gap-2">
            {THEME_OPTIONS.map(option => {
              const isSelected = !isSystem && preference === option.id;
              const isResolved = resolvedTheme === option.id;
              return (
                <button
                  key={option.id}
                  type="button"
                  role="menuitemradio"
                  aria-checked={isSelected}
                  onClick={() => {
                    onSelect(option.id);
                    setOpen(false);
                  }}
                  className={`group flex flex-col text-left rounded-xl border p-2 transition duration-150 cursor-pointer ${
                    isSelected
                      ? 'border-[var(--wbx-primary)] bg-[var(--wbx-primary-soft)]'
                      : 'border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)] hover:border-[var(--wbx-border-strong)] hover:bg-[var(--wbx-surface-hover)]'
                  }`}
                >
                  {/* 迷你界面结构缩略预览 */}
                  <div
                    className="w-full h-[50px] rounded-[7px] overflow-hidden flex border mb-2"
                    style={{
                      backgroundColor: option.preview.canvas,
                      borderColor: option.preview.cardBorder,
                    }}
                    aria-hidden="true"
                  >
                    <div
                      className="w-[28%] h-full p-1.5 flex flex-col gap-1 border-r"
                      style={{
                        backgroundColor: option.preview.sidebar,
                        borderColor: option.preview.sidebarBorder,
                      }}
                    >
                      <span
                        className="block w-full h-1.5 rounded-full opacity-90"
                        style={{ backgroundColor: option.preview.accent }}
                      />
                      <span
                        className="block w-[78%] h-1 rounded-full opacity-35"
                        style={{ backgroundColor: option.mode === 'dark' || option.id === 'ink-ivory' ? '#E2E8F0' : '#44403C' }}
                      />
                      <span
                        className="block w-[62%] h-1 rounded-full opacity-25"
                        style={{ backgroundColor: option.mode === 'dark' || option.id === 'ink-ivory' ? '#E2E8F0' : '#44403C' }}
                      />
                    </div>
                    <div className="flex-1 p-1.5 flex flex-col gap-1">
                      <div
                        className="w-full h-2.5 rounded-[3px] border flex items-center justify-end px-1"
                        style={{
                          backgroundColor: option.preview.card,
                          borderColor: option.preview.cardBorder,
                        }}
                      >
                        <span
                          className="block w-3 h-1 rounded-full"
                          style={{ backgroundColor: option.preview.accent }}
                        />
                      </div>
                      <div
                        className="flex-1 rounded-[4px] border p-1 flex flex-col justify-between"
                        style={{
                          backgroundColor: option.preview.card,
                          borderColor: option.preview.cardBorder,
                        }}
                      >
                        <span
                          className="block w-[55%] h-1 rounded-full opacity-65"
                          style={{ backgroundColor: option.preview.ink }}
                        />
                        <div className="flex items-center gap-1">
                          <span
                            className="block w-4 h-1.5 rounded-[2px]"
                            style={{ backgroundColor: option.preview.accent }}
                          />
                          <span
                            className="block flex-1 h-1.5 rounded-[2px] opacity-20"
                            style={{ backgroundColor: option.preview.ink }}
                          />
                        </div>
                      </div>
                    </div>
                  </div>

                  <div className="flex items-center justify-between gap-1">
                    <span className="text-[12.5px] font-semibold text-[var(--wbx-text)] leading-tight">
                      {option.label}
                    </span>
                    {isSelected ? (
                      <Check
                        className="w-3.5 h-3.5 text-[var(--wbx-primary)] shrink-0"
                        aria-hidden="true"
                      />
                    ) : isSystem && isResolved ? (
                      <span className="text-[10px] font-medium text-[var(--wbx-primary)] shrink-0">
                        当前
                      </span>
                    ) : null}
                  </div>
                  <span className="text-[11px] text-[var(--wbx-text-muted)] leading-snug mt-0.5 truncate">
                    {option.summary}
                  </span>
                </button>
              );
            })}
          </div>

          <div className="mt-2.5 pt-2.5 border-t border-[var(--wbx-border)]">
            <button
              type="button"
              role="menuitemradio"
              aria-checked={isSystem}
              onClick={() => {
                onSelect('system');
                setOpen(false);
              }}
              className={`w-full flex items-center justify-between gap-2 px-2.5 py-2 rounded-xl border text-left transition duration-150 cursor-pointer ${
                isSystem
                  ? 'border-[var(--wbx-primary)] bg-[var(--wbx-primary-soft)] text-[var(--wbx-text)]'
                  : 'border-transparent hover:bg-[var(--wbx-surface-hover)] text-[var(--wbx-text-secondary)]'
              }`}
            >
              <span className="flex items-center gap-2 min-w-0">
                <Monitor
                  className={`w-3.5 h-3.5 shrink-0 ${
                    isSystem ? 'text-[var(--wbx-primary)]' : 'text-[var(--wbx-text-muted)]'
                  }`}
                  aria-hidden="true"
                />
                <span className="min-w-0">
                  <span className="block text-[12px] font-medium text-[var(--wbx-text)] leading-tight">
                    跟随系统外观
                  </span>
                  <span className="block text-[10.5px] text-[var(--wbx-text-muted)] mt-0.5">
                    浅色用墨玉双色 · 深色用曜石暗夜
                  </span>
                </span>
              </span>
              {isSystem && (
                <Check
                  className="w-3.5 h-3.5 text-[var(--wbx-primary)] shrink-0"
                  aria-hidden="true"
                />
              )}
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
