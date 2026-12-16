import React, { Fragment, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  Calendar as CalendarIcon,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  ChevronsLeft,
  ChevronsRight,
} from 'lucide-react';
import {
  advanceCalendarRangeSelection,
  buildCalendarMonthGrid,
  buildCalendarYearMonths,
  computeDateRangeSpanDays,
  formatDateTriggerMeta,
  type CalendarDayCell,
  type CalendarMonthCell,
} from '../lib/workbench';

const WEEKDAYS = ['一', '二', '三', '四', '五', '六', '日'];

function pad2(n: number): string {
  return String(n).padStart(2, '0');
}

function daysInMonthUTC(year: number, month1Based: number): number {
  return new Date(Date.UTC(year, month1Based, 0)).getUTCDate();
}

function getShanghaiTodayStr(): string {
  const parts = new Intl.DateTimeFormat('en-US', {
    timeZone: 'Asia/Shanghai',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }).formatToParts(new Date());
  const pick = (t: string) => parts.find(p => p.type === t)?.value || '';
  return `${pick('year')}-${pick('month')}-${pick('day')}`;
}

export interface WorkbenchDatePickerProps {
  value: string;
  onChange: (value: string) => void;
  onRangeChange?: (start: string, end: string) => void;
  mode?: 'date' | 'month' | 'range';
  min?: string;
  max?: string;
  disabled?: boolean;
  ariaLabel?: string;
  placeholder?: string;
  rangeRole?: 'start' | 'end';
  rangeStart?: string;
  rangeEnd?: string;
  today?: string;
  allowClear?: boolean;
  align?: 'left' | 'right';
  compact?: boolean;
  prefixLabel?: string;
  activeHighlight?: boolean;
  className?: string;
}

export function WorkbenchDatePicker({
  value,
  onChange,
  onRangeChange,
  mode = 'date',
  min,
  max,
  disabled = false,
  ariaLabel,
  placeholder,
  rangeRole,
  rangeStart,
  rangeEnd,
  today: todayProp,
  allowClear = false,
  align = 'left',
  compact = false,
  prefixLabel,
  activeHighlight = false,
  className = '',
}: WorkbenchDatePickerProps) {
  const todayDate = useMemo(() => todayProp || getShanghaiTodayStr(), [todayProp]);
  const todayMonth = todayDate.slice(0, 7);
  const [open, setOpen] = useState(false);
  const [pickingMonthView, setPickingMonthView] = useState(false);
  const [pickingStep, setPickingStep] = useState<'start' | 'end'>('start');
  const [hoverDate, setHoverDate] = useState('');
  const rootRef = useRef<HTMLDivElement | null>(null);
  const popoverRef = useRef<HTMLDivElement | null>(null);
  const [popoverStyle, setPopoverStyle] = useState<React.CSSProperties | null>(null);

  const parseInitialYearMonth = () => {
    const source = (
      (mode === 'range' ? rangeStart || rangeEnd : value) ||
      rangeStart ||
      max ||
      todayDate ||
      '2026-01-01'
    ).trim();
    const match = /^(\d{4})-(\d{2})/.exec(source);
    if (match) {
      return { year: Number(match[1]), month: Number(match[2]) };
    }
    return { year: 2026, month: 1 };
  };

  const [viewYear, setViewYear] = useState(() => parseInitialYearMonth().year);
  const [viewMonth, setViewMonth] = useState(() => parseInitialYearMonth().month);

  useEffect(() => {
    if (open) {
      const parsed = parseInitialYearMonth();
      setViewYear(parsed.year);
      setViewMonth(parsed.month);
      setPickingMonthView(false);
      setPickingStep('start');
      setHoverDate('');
    }
  }, [open]);

  useEffect(() => {
    if (disabled && open) {
      setOpen(false);
    }
  }, [disabled, open]);

  const updatePopoverPosition = useCallback(() => {
    const anchor = rootRef.current;
    if (!anchor) return;
    const rect = anchor.getBoundingClientRect();
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const margin = 12;
    const gap = 7;
    const measuredW = popoverRef.current?.offsetWidth || 288;
    const popW = Math.min(measuredW, vw - margin * 2);
    const popH = popoverRef.current?.offsetHeight || 330;

    let left = align === 'right' ? rect.right - popW : rect.left;
    if (left + popW > vw - margin) {
      left = vw - margin - popW;
    }
    if (left < margin) {
      left = margin;
    }

    const spaceBelow = vh - rect.bottom - margin;
    const spaceAbove = rect.top - margin;
    let top: number;
    if (spaceBelow >= popH + gap || spaceBelow >= spaceAbove) {
      top = Math.min(rect.bottom + gap, Math.max(margin, vh - margin - popH));
    } else {
      top = Math.max(margin, rect.top - gap - popH);
    }

    setPopoverStyle({
      position: 'fixed',
      top: `${Math.round(top)}px`,
      left: `${Math.round(left)}px`,
      right: 'auto',
      bottom: 'auto',
      zIndex: 1200,
      maxHeight: `calc(100vh - ${margin * 2}px)`,
      overflowY: 'auto',
    });
  }, [align]);

  useLayoutEffect(() => {
    if (!open) {
      setPopoverStyle(null);
      return;
    }
    updatePopoverPosition();
    const rafId = window.requestAnimationFrame(updatePopoverPosition);
    const handleReposition = () => updatePopoverPosition();
    window.addEventListener('resize', handleReposition);
    window.addEventListener('scroll', handleReposition, true);
    return () => {
      window.cancelAnimationFrame(rafId);
      window.removeEventListener('resize', handleReposition);
      window.removeEventListener('scroll', handleReposition, true);
    };
  }, [open, updatePopoverPosition, pickingMonthView, viewYear, viewMonth]);

  useEffect(() => {
    if (!open) return;
    const handleOutside = (event: MouseEvent) => {
      const target = event.target as Node;
      if (
        rootRef.current &&
        !rootRef.current.contains(target) &&
        (!popoverRef.current || !popoverRef.current.contains(target))
      ) {
        setOpen(false);
      }
    };
    const handleKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        setOpen(false);
      }
    };
    document.addEventListener('mousedown', handleOutside);
    document.addEventListener('keydown', handleKey);
    return () => {
      document.removeEventListener('mousedown', handleOutside);
      document.removeEventListener('keydown', handleKey);
    };
  }, [open]);

  const shiftMonth = (deltaMonths: number) => {
    const d = new Date(Date.UTC(viewYear, viewMonth - 1 + deltaMonths, 1));
    setViewYear(d.getUTCFullYear());
    setViewMonth(d.getUTCMonth() + 1);
  };

  const shiftYear = (deltaYears: number) => {
    setViewYear(prev => prev + deltaYears);
  };

  const effectiveRangeStart = useMemo(() => {
    if (mode === 'range' && pickingStep === 'end' && hoverDate && rangeStart) {
      return hoverDate < rangeStart ? hoverDate : rangeStart;
    }
    return rangeStart;
  }, [mode, pickingStep, hoverDate, rangeStart]);

  const effectiveRangeEnd = useMemo(() => {
    if (mode === 'range' && pickingStep === 'end' && hoverDate && rangeStart) {
      return hoverDate < rangeStart ? rangeStart : hoverDate;
    }
    return rangeEnd;
  }, [mode, pickingStep, hoverDate, rangeStart, rangeEnd]);

  const dayCells = useMemo(
    () =>
      buildCalendarMonthGrid(viewYear, viewMonth, {
        selectedDate: mode === 'range' ? effectiveRangeStart : value,
        todayDate,
        rangeStart: effectiveRangeStart,
        rangeEnd: effectiveRangeEnd,
        minDate: min,
        maxDate: max,
      }),
    [viewYear, viewMonth, mode, value, todayDate, effectiveRangeStart, effectiveRangeEnd, min, max],
  );

  const monthCells = useMemo(
    () =>
      buildCalendarYearMonths(viewYear, {
        selectedMonth: mode === 'month' ? value.slice(0, 7) : `${viewYear}-${pad2(viewMonth)}`,
        todayMonth,
        rangeStartMonth: effectiveRangeStart ? effectiveRangeStart.slice(0, 7) : undefined,
        rangeEndMonth: effectiveRangeEnd ? effectiveRangeEnd.slice(0, 7) : undefined,
        minMonth: min ? min.slice(0, 7) : undefined,
        maxMonth: max ? max.slice(0, 7) : undefined,
      }),
    [viewYear, viewMonth, mode, value, todayMonth, effectiveRangeStart, effectiveRangeEnd, min, max],
  );

  const triggerMeta = useMemo(
    () => formatDateTriggerMeta(value, mode, placeholder, rangeStart, rangeEnd),
    [value, mode, placeholder, rangeStart, rangeEnd],
  );

  const compactRangeText = useMemo(() => {
    if (mode === 'range' && rangeStart && rangeEnd) {
      if (rangeStart === rangeEnd) return rangeStart;
      if (rangeStart.slice(0, 4) === rangeEnd.slice(0, 4)) {
        return `${rangeStart} ~ ${rangeEnd.slice(5)}`;
      }
      return `${rangeStart} ~ ${rangeEnd}`;
    }
    return triggerMeta.primaryText;
  }, [mode, rangeStart, rangeEnd, triggerMeta.primaryText]);

  const spanDays = useMemo(
    () =>
      mode === 'date' || mode === 'range'
        ? computeDateRangeSpanDays(effectiveRangeStart, effectiveRangeEnd)
        : null,
    [mode, effectiveRangeStart, effectiveRangeEnd],
  );

  const clampDate = (candidate: string): string => {
    let res = candidate;
    if (min && res < min) res = min;
    if (max && res > max) res = max;
    return res;
  };

  const applyRangeValues = (nextStart: string, nextEnd: string) => {
    if (onRangeChange) {
      onRangeChange(nextStart, nextEnd);
    } else {
      onChange(nextStart);
    }
  };

  const handleSelectDay = (cell: CalendarDayCell) => {
    if (cell.isDisabled || disabled) return;
    if (mode === 'range') {
      const next = advanceCalendarRangeSelection(
        rangeStart || '',
        rangeEnd || '',
        cell.dateStr,
        pickingStep,
      );
      applyRangeValues(next.start, next.end);
      setPickingStep(next.nextStep);
      setHoverDate('');
      if (next.completed) {
        setOpen(false);
      }
      return;
    }
    onChange(cell.dateStr);
    setOpen(false);
  };

  const handleSelectMonth = (cell: CalendarMonthCell) => {
    if (cell.isDisabled || disabled) return;
    if (mode === 'month') {
      onChange(cell.monthStr);
      setOpen(false);
    } else {
      setViewMonth(cell.month);
      setPickingMonthView(false);
    }
  };

  const handleQuickToday = () => {
    if (disabled) return;
    if (mode === 'month') {
      const target2 = max && todayMonth > max.slice(0, 7) ? max.slice(0, 7) : todayMonth;
      onChange(target2);
      setOpen(false);
      return;
    }
    const target = clampDate(todayDate);
    if (mode === 'range') {
      applyRangeValues(target, target);
      setPickingStep('start');
      setHoverDate('');
      setOpen(false);
      return;
    }
    onChange(target);
    setOpen(false);
  };

  const handleQuickMonthEdge = (edge: 'first' | 'last') => {
    if (disabled) return;
    const totalDays = daysInMonthUTC(viewYear, viewMonth);
    const rawFirst = `${viewYear}-${pad2(viewMonth)}-01`;
    const rawLast = `${viewYear}-${pad2(viewMonth)}-${pad2(totalDays)}`;
    const firstStr = clampDate(rawFirst);
    const lastStr = clampDate(rawLast);
    if (mode === 'range') {
      if (max && rawFirst > max) return;
      if (min && rawLast < min) return;
      if (edge === 'first') {
        const capEnd = clampDate(todayDate);
        const endTarget = capEnd < firstStr ? firstStr : capEnd > lastStr ? lastStr : capEnd;
        applyRangeValues(firstStr, endTarget);
      } else {
        if (firstStr > lastStr) return;
        applyRangeValues(firstStr, lastStr);
      }
      setPickingStep('start');
      setHoverDate('');
      setOpen(false);
      return;
    }
    const raw = edge === 'first' ? firstStr : lastStr;
    if ((min && raw < min) || (max && raw > max)) return;
    onChange(raw);
    setOpen(false);
  };

  const yesterdayDate = useMemo(() => {
    const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(todayDate);
    if (!match) return todayDate;
    const d = new Date(Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3])));
    d.setUTCDate(d.getUTCDate() - 1);
    return d.toISOString().slice(0, 10);
  }, [todayDate]);

  const isCappedBeforeToday = Boolean(max && max < todayDate);
  const quickTodayLabel =
    mode === 'month'
      ? '本月'
      : max && max === yesterdayDate
        ? '昨天'
        : isCappedBeforeToday
          ? '最新可选'
          : '今天';
  const showMonthGrid = mode === 'month' || pickingMonthView;
  const canToggleMonthView = mode === 'date' || mode === 'range';

  return (
    <div
      ref={rootRef}
      className={`wb-datepicker ${compact ? '!w-auto inline-flex relative' : ''} ${open ? 'is-open' : ''} ${disabled ? 'is-disabled' : ''} ${className}`}
    >
      {compact ? (
        <button
          type="button"
          aria-label={ariaLabel}
          aria-haspopup="dialog"
          aria-expanded={open}
          disabled={disabled}
          onClick={() => !disabled && setOpen(prev => !prev)}
          className={`inline-flex h-[34px] items-center gap-1.5 rounded-lg border px-2.5 text-xs transition-all cursor-pointer select-none whitespace-nowrap ${
            open || activeHighlight
              ? 'border-[var(--wbx-primary)] bg-[var(--wbx-primary-soft)] text-[var(--wbx-primary)] font-semibold shadow-2xs'
              : 'border-[var(--wbx-border)] bg-[var(--wbx-surface-subtle)] text-[var(--wbx-text-secondary)] font-medium hover:border-[var(--wbx-primary-border)] hover:bg-[var(--wbx-primary-soft-hover)] hover:text-[var(--wbx-primary)]'
          } ${disabled ? 'opacity-50 cursor-not-allowed' : ''}`}
        >
          <CalendarIcon
            size={13}
            aria-hidden="true"
            className={open || activeHighlight ? 'text-[var(--wbx-primary)] shrink-0' : 'text-[var(--wbx-text-muted)] shrink-0'}
          />
          {prefixLabel && (
            <>
              <span className={open || activeHighlight ? 'text-[var(--wbx-primary)]' : 'text-[var(--wbx-text-secondary)]'}>
                {prefixLabel}
              </span>
              <span className="text-[var(--wbx-text-subtle)]" aria-hidden="true">
                ·
              </span>
            </>
          )}
          <span className="tabular-nums tracking-tight">{compactRangeText}</span>
          {mode !== 'month' && triggerMeta.badgeText && (
            <span
              className={`rounded px-1.5 py-0.2 text-[11px] font-medium tabular-nums ${
                open || activeHighlight
                  ? 'bg-[var(--wbx-primary-solid)] text-white'
                  : 'bg-[var(--wbx-surface-muted)] text-[var(--wbx-text-secondary)]'
              }`}
            >
              {triggerMeta.badgeText}
            </span>
          )}
          <ChevronDown
            size={13}
            aria-hidden="true"
            className={`transition-transform duration-150 ${
              open ? 'rotate-180 text-[var(--wbx-primary)]' : 'text-[var(--wbx-text-subtle)]'
            }`}
          />
        </button>
      ) : (
        <button
          type="button"
          aria-label={ariaLabel}
          aria-haspopup="dialog"
          aria-expanded={open}
          disabled={disabled}
          onClick={() => !disabled && setOpen(prev => !prev)}
          className={`wb-datepicker-trigger ${open ? 'is-open' : ''} ${triggerMeta.isEmpty ? 'is-empty' : ''}`}
        >
          <span className="wb-dp-trigger-icon" aria-hidden="true">
            <CalendarIcon size={14} />
          </span>
          <span className="wb-dp-trigger-value">{triggerMeta.primaryText}</span>
          {triggerMeta.badgeText && (
            <span className="wb-dp-trigger-badge">{triggerMeta.badgeText}</span>
          )}
          <ChevronDown
            size={14}
            aria-hidden="true"
            className={`wb-dp-trigger-chevron ${open ? 'is-rotated' : ''}`}
          />
        </button>
      )}

      {open &&
        createPortal(
          <div
            ref={popoverRef}
            role="dialog"
            aria-modal="false"
            aria-label={`${ariaLabel || '日期'}选择面板`}
            className="wb-datepicker-popover"
            style={popoverStyle || { position: 'fixed', top: '-9999px', left: '-9999px', visibility: 'hidden' }}
          >
          <div className="wb-dp-header">
            <div className="wb-dp-nav-group">
              <button
                type="button"
                aria-label="上一年"
                onClick={() => shiftYear(-1)}
                className="wb-dp-nav-btn"
              >
                <ChevronsLeft size={14} />
              </button>
              {!showMonthGrid && (
                <button
                  type="button"
                  aria-label="上一月"
                  onClick={() => shiftMonth(-1)}
                  className="wb-dp-nav-btn"
                >
                  <ChevronLeft size={14} />
                </button>
              )}
            </div>

            <button
              type="button"
              onClick={() => {
                if (canToggleMonthView) setPickingMonthView(prev => !prev);
              }}
              className={`wb-dp-header-title ${canToggleMonthView ? 'is-interactive' : ''}`}
              title={
                canToggleMonthView
                  ? pickingMonthView
                    ? '返回日期视图'
                    : '点击快速切换月份'
                  : undefined
              }
            >
              <span>
                {viewYear}年 {!showMonthGrid && `${pad2(viewMonth)}月`}
              </span>
              {canToggleMonthView && (
                <ChevronDown
                  size={13}
                  className={`wb-dp-title-chevron ${pickingMonthView ? 'is-rotated' : ''}`}
                />
              )}
            </button>

            <div className="wb-dp-nav-group">
              {!showMonthGrid && (
                <button
                  type="button"
                  aria-label="下一月"
                  onClick={() => shiftMonth(1)}
                  className="wb-dp-nav-btn"
                >
                  <ChevronRight size={14} />
                </button>
              )}
              <button
                type="button"
                aria-label="下一年"
                onClick={() => shiftYear(1)}
                className="wb-dp-nav-btn"
              >
                <ChevronsRight size={14} />
              </button>
            </div>
          </div>

          {((mode === 'date' && (rangeStart || rangeEnd)) || mode === 'range') && (
            <div className="wb-dp-range-banner">
              <div className="wb-dp-range-steps">
                <button
                  type="button"
                  disabled={mode !== 'range'}
                  title={mode === 'range' ? '点击重选开始日' : undefined}
                  onClick={() => {
                    if (mode === 'range') {
                      setPickingStep('start');
                      setHoverDate('');
                    }
                  }}
                  className={`wb-dp-step-chip ${
                    (mode === 'range' ? pickingStep === 'start' : rangeRole !== 'end')
                      ? 'is-active'
                      : ''
                  }`}
                >
                  <span className="wb-dp-step-dot" aria-hidden="true">起</span>
                  <span className="wb-dp-step-val tabular-nums">
                    {effectiveRangeStart || '选开始日'}
                  </span>
                </button>
                <span className="wb-dp-range-arrow" aria-hidden="true">→</span>
                <button
                  type="button"
                  disabled={mode !== 'range' || !rangeStart}
                  title={mode === 'range' ? '点击选择结束日' : undefined}
                  onClick={() => {
                    if (mode === 'range' && rangeStart) {
                      setPickingStep('end');
                      setHoverDate('');
                    }
                  }}
                  className={`wb-dp-step-chip ${
                    (mode === 'range' ? pickingStep === 'end' : rangeRole === 'end')
                      ? 'is-active'
                      : ''
                  }`}
                >
                  <span className="wb-dp-step-dot" aria-hidden="true">止</span>
                  <span className="wb-dp-step-val tabular-nums">
                    {mode === 'range' && pickingStep === 'end' && !hoverDate
                      ? '点选结束日'
                      : effectiveRangeEnd || '选结束日'}
                  </span>
                </button>
              </div>
              {spanDays !== null && <span className="wb-dp-span-badge tabular-nums">{spanDays}天</span>}
            </div>
          )}

          {showMonthGrid ? (
            <div className="wb-dp-month-grid" role="grid" aria-label="月份选择网格">
              {monthCells.map(cell => (
                <button
                  key={cell.monthStr}
                  type="button"
                  disabled={cell.isDisabled}
                  aria-selected={cell.isSelected}
                  onClick={() => handleSelectMonth(cell)}
                  className={[
                    'wb-dp-month-cell',
                    cell.isSelected ? 'is-selected' : '',
                    !cell.isSelected && (cell.isRangeStart || cell.isRangeEnd) ? 'is-range-edge' : '',
                    cell.isInRange && !cell.isSelected ? 'is-in-range' : '',
                    cell.isCurrentMonth ? 'is-today' : '',
                    cell.isDisabled ? 'is-disabled' : '',
                  ]
                    .filter(Boolean)
                    .join(' ')}
                >
                  <span>{cell.label}</span>
                  {cell.isCurrentMonth && <i className="wb-dp-today-dot" aria-hidden="true" />}
                </button>
              ))}
            </div>
          ) : (
            <Fragment>
              <div className="wb-dp-weekdays" aria-hidden="true">
                {WEEKDAYS.map((dayLabel, idx) => (
                  <span
                    key={dayLabel}
                    className={`wb-dp-weekday ${idx >= 5 ? 'is-weekend' : ''}`}
                  >
                    {dayLabel}
                  </span>
                ))}
              </div>
              <div
                className="wb-dp-grid"
                role="grid"
                aria-label="日期选择网格"
                onMouseLeave={() => {
                  if (mode === 'range' && hoverDate) setHoverDate('');
                }}
              >
                {dayCells.map(cell => {
                  const isRangeSingle = Boolean(cell.isRangeStart && cell.isRangeEnd);
                  const isSelectedCell =
                    mode === 'range'
                      ? cell.isRangeStart || cell.isRangeEnd
                      : cell.isSelected;
                  const isHoverPreview = Boolean(
                    mode === 'range' &&
                      pickingStep === 'end' &&
                      hoverDate &&
                      (cell.isInRange || cell.isRangeStart || cell.isRangeEnd),
                  );
                  const edgeTag =
                    mode === 'range' || rangeStart || rangeEnd
                      ? isRangeSingle
                        ? '起止'
                        : cell.isRangeStart
                          ? '起'
                          : cell.isRangeEnd
                            ? '止'
                            : ''
                      : '';
                  return (
                    <button
                      key={cell.dateStr}
                      type="button"
                      disabled={cell.isDisabled}
                      aria-label={`${cell.year}年${cell.month}月${cell.day}日`}
                      aria-selected={isSelectedCell}
                      onMouseEnter={() => {
                        if (mode === 'range' && pickingStep === 'end' && !cell.isDisabled) {
                          setHoverDate(cell.dateStr);
                        }
                      }}
                      onClick={() => handleSelectDay(cell)}
                      className={[
                        'wb-dp-day',
                        cell.inCurrentMonth ? 'is-current-month' : 'is-outside-month',
                        cell.isWeekend && cell.inCurrentMonth ? 'is-weekend' : '',
                        cell.isToday ? 'is-today' : '',
                        isSelectedCell ? 'is-selected' : '',
                        cell.isRangeStart ? 'is-range-start' : '',
                        cell.isRangeEnd ? 'is-range-end' : '',
                        isRangeSingle ? 'is-range-single' : '',
                        !isSelectedCell && (cell.isRangeStart || cell.isRangeEnd)
                          ? 'is-range-edge'
                          : '',
                        cell.isInRange && !isSelectedCell ? 'is-in-range' : '',
                        isHoverPreview ? 'is-hover-preview' : '',
                        cell.isDisabled ? 'is-disabled' : '',
                      ]
                        .filter(Boolean)
                        .join(' ')}
                    >
                      <span className="wb-dp-day-num">{cell.day}</span>
                      {edgeTag ? (
                        <span className="wb-dp-day-tag" aria-hidden="true">
                          {edgeTag}
                        </span>
                      ) : (
                        cell.isToday && <i className="wb-dp-today-dot" aria-hidden="true" />
                      )}
                    </button>
                  );
                })}
              </div>
            </Fragment>
          )}

          <div className="wb-dp-footer">
            <div className="wb-dp-quick-actions">
              <button
                type="button"
                onClick={handleQuickToday}
                className="wb-dp-quick-btn is-accent"
              >
                {quickTodayLabel}
              </button>
              {canToggleMonthView && !pickingMonthView && (
                <Fragment>
                  <button
                    type="button"
                    onClick={() => handleQuickMonthEdge('first')}
                    className="wb-dp-quick-btn"
                  >
                    {mode === 'range' ? (isCappedBeforeToday ? '月初至昨日' : '月初至今') : '月初'}
                  </button>
                  <button
                    type="button"
                    onClick={() => handleQuickMonthEdge('last')}
                    className="wb-dp-quick-btn"
                  >
                    {mode === 'range' ? '当月整月' : '月末'}
                  </button>
                </Fragment>
              )}
              {allowClear && value && (
                <button
                  type="button"
                  onClick={() => {
                    onChange('');
                    setOpen(false);
                  }}
                  className="wb-dp-quick-btn is-muted"
                >
                  清除
                </button>
              )}
            </div>
            <button
              type="button"
              onClick={() => setOpen(false)}
              className="wb-dp-confirm-btn"
            >
              确定
            </button>
          </div>
        </div>,
          document.body,
        )}
    </div>
  );
}

