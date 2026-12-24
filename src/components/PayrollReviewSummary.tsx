import React, { useMemo, useState } from 'react';
import { AlertTriangle, ArrowRight, Check, CheckCircle2, Copy, History, RefreshCw, ShieldAlert, Tag, UserCheck, UserX } from 'lucide-react';
import { copyTextToClipboard, formatPayrollDateTime } from '../lib/payrollQueue';

export interface PayrollRefreshHistoryEntry {
  run_id?: string;
  time?: string;
  targets?: string[];
  backup_name?: string;
  elapsed_seconds?: number;
  price?: {
    riders_filled?: number;
    daily_filled?: number;
    riders_adjusted?: number;
    daily_adjusted?: number;
    remaining_no_price_riders?: number;
    changed_riders?: Array<{
      team?: string;
      rider_id?: string;
      rider_name?: string;
      change_type?: string;
      old_price?: string | number;
      new_price?: string | number;
    }>;
    changed_riders_total?: number;
  };
  binding?: {
    binding_improved?: number;
    binding_changed?: number;
    remaining_unbound?: number;
    changed_bindings?: Array<{
      team?: string;
      rider_id?: string;
      rider_name?: string;
      old_status?: string;
      new_status?: string;
    }>;
    changed_bindings_total?: number;
  };
}

export interface PayrollReview {
  version: number;
  status: 'pending_review';
  batch_id: string;
  city?: string;
  start?: string;
  end?: string;
  metrics: { key: string; label: string; value: number | null; unit: string; note: string }[];
  issues: { code: string; label: string; count?: number; location?: string; rows?: { row: number; same_as: number }[] }[];
  sources: { kind: string; label: string; status: string; files: { name: string; sha256?: string }[] }[];
  template: { name: string; sha256?: string };
  deduction_version?: string;
  input_check: string;
  money_check: string;
  export_error?: string;
  no_price_details?: string[][];
  unbound_details?: string[][];
  roster_check_details?: string[][];
  refresh_history?: PayrollRefreshHistoryEntry[];
}

function buildSectionText(title: string, headers: string[], rows: string[][]): string {
  if (!rows.length) return '';
  return [
    `【${title}（${rows.length} 条）】`,
    headers.join('\t'),
    ...rows.map(row => row.map(cell => String(cell ?? '').replace(/[\r\n\t]+/g, ' ').trim()).join('\t')),
  ].join('\n');
}

function buildExceptionDetailText(
  noPriceRows: string[][],
  unboundRows: string[][],
  rosterCheckRows: string[][] = [],
): string {
  const sections: string[] = [];
  if (noPriceRows.length > 0) {
    sections.push(
      buildSectionText('蓝橙无单价明细', ['团队名称', '骑手ID', '骑手姓名', '蓝橙无单价日期'], noPriceRows),
    );
  }
  if (unboundRows.length > 0) {
    sections.push(
      buildSectionText('发薪工具未绑名单', ['团队名称', '骑手ID', '骑手姓名', '绑定情况'], unboundRows),
    );
  }
  if (rosterCheckRows.length > 0) {
    sections.push(
      buildSectionText('名单核对', ['团队名称', '申请骑手ID', '骑手姓名', '正确骑手ID', '核对结果'], rosterCheckRows),
    );
  }
  return sections.join('\n\n');
}

const REDUNDANT_ISSUE_CODES = new Set(['no_price', 'unbound', 'no_price_records', 'unbound_records']);

function isRedundantIssue(issue: PayrollReview['issues'][number]): boolean {
  if (REDUNDANT_ISSUE_CODES.has(issue.code)) return true;
  const label = String(issue.label || '');
  return label.includes('无单价') || label.includes('未绑定');
}

export function isBoundStatus(status?: string | null): boolean {
  const text = String(status ?? '').trim();
  if (text.includes('已绑定') || text.includes('已签约')) return true;
  if (text.includes('审批通过') && (text.includes('代发') || text.includes('代领'))) return true;
  return false;
}

export function filterUnboundRows(rows?: string[][] | null): string[][] {
  if (!Array.isArray(rows)) return [];
  return rows.filter(row => !isBoundStatus(row?.[3]));
}

export function PayrollReviewSummary({ review }: { review?: PayrollReview }) {
  const [copiedScope, setCopiedScope] = useState<'all' | 'no_price' | 'unbound' | string | null>(null);
  const refreshHistory = Array.isArray(review?.refresh_history) ? review!.refresh_history! : [];

  const hasNoPriceArray = Array.isArray(review?.no_price_details);
  const noPriceRows = hasNoPriceArray ? review!.no_price_details! : [];
  const hasUnboundArray = Array.isArray(review?.unbound_details);
  const rawUnboundRows = hasUnboundArray ? review!.unbound_details! : [];
  const unboundRows = useMemo(() => filterUnboundRows(rawUnboundRows), [rawUnboundRows]);
  const hasRosterCheckArray = Array.isArray(review?.roster_check_details);
  const rosterCheckRows = hasRosterCheckArray ? review!.roster_check_details! : [];
  const hasDetailArrays = hasNoPriceArray || hasUnboundArray || hasRosterCheckArray;

  const allDetailText = useMemo(
    () => buildExceptionDetailText(noPriceRows, unboundRows, rosterCheckRows),
    [noPriceRows, unboundRows, rosterCheckRows],
  );
  const noPriceText = useMemo(
    () => buildSectionText('蓝橙无单价明细', ['团队名称', '骑手ID', '骑手姓名', '蓝橙无单价日期'], noPriceRows),
    [noPriceRows],
  );
  const unboundText = useMemo(
    () => buildSectionText('发薪工具未绑名单', ['团队名称', '骑手ID', '骑手姓名', '绑定情况'], unboundRows),
    [unboundRows],
  );
  const rosterCheckText = useMemo(
    () => buildSectionText('名单核对', ['团队名称', '申请骑手ID', '骑手姓名', '正确骑手ID', '核对结果'], rosterCheckRows),
    [rosterCheckRows],
  );

  if (!review) {
    return (
      <section className="pq-review-card" aria-label="核算业务复核">
        <div className="pq-review-empty">
          <AlertTriangle size={16} aria-hidden="true" />
          <div>
            <strong>待人工复核</strong>
            <p>本批次未保存统一复核摘要，请查看原工作簿与资料清单。</p>
          </div>
        </div>
      </section>
    );
  }

  const primary = new Set(['applicants', 'no_price', 'unbound', 'intercepted']);
  const primaryMetrics = review.metrics
    .filter(metric => primary.has(metric.key))
    .map(metric => {
      if (metric.key === 'no_price') {
        return {
          ...metric,
          label: '无单价人数',
          unit: '人',
          value: hasNoPriceArray ? noPriceRows.length : metric.value,
        };
      }
      if (metric.key === 'unbound' && hasUnboundArray) {
        return { ...metric, value: unboundRows.length };
      }
      return metric;
    });
  const noPriceMetric = hasNoPriceArray
    ? noPriceRows.length
    : (review.metrics.find(m => m.key === 'no_price')?.value ?? 0);
  const unboundMetric = hasUnboundArray
    ? unboundRows.length
    : (review.metrics.find(m => m.key === 'unbound')?.value ?? 0);
  const legacyMissingDetails = !hasDetailArrays && ((noPriceMetric ?? 0) > 0 || (unboundMetric ?? 0) > 0);
  const totalDetailRows = noPriceRows.length + unboundRows.length + rosterCheckRows.length;
  const extraIssues = (review.issues || []).filter(issue => !isRedundantIssue(issue));
  const alertCount =
    (noPriceRows.length > 0 ? 1 : 0) +
    (unboundRows.length > 0 ? 1 : 0) +
    (rosterCheckRows.length > 0 ? 1 : 0) +
    extraIssues.length;

  const triggerCopy = async (scope: 'all' | 'no_price' | 'unbound' | 'roster_check', text: string) => {
    if (!text) return;
    const ok = await copyTextToClipboard(text);
    if (ok) {
      setCopiedScope(scope);
      window.setTimeout(() => setCopiedScope(curr => (curr === scope ? null : curr)), 1800);
    }
  };

  return (
    <section className="pq-review-card" aria-label="核算业务复核">
      <header className="pq-review-head">
        <div className="pq-review-head-main">
          <h3>已生成 · 待人工复核</h3>
          {review.city && (
            <span className="pq-review-subtitle tabular-nums">
              {review.city} · {review.start} 至 {review.end} · 批次 {review.batch_id.slice(0, 8).toUpperCase()}
            </span>
          )}
        </div>
        <span className={`pq-review-badge${alertCount > 0 ? ' is-warn' : ' is-clean'}`}>
          {alertCount > 0 ? `${alertCount} 项需核对` : '无异常项'}
        </span>
      </header>

      {/* 4 项核心 KPI 指标卡 */}
      <dl className="pq-review-kpis">
        {primaryMetrics.map(metric => {
          const val = metric.value;
          const isAlert =
            val != null &&
            val > 0 &&
            (metric.key === 'no_price' || metric.key === 'unbound' || metric.key === 'intercepted');
          const tone =
            metric.key === 'intercepted' && isAlert
              ? 'danger'
              : isAlert
                ? 'warn'
                : metric.key === 'applicants'
                  ? 'primary'
                  : 'ok';
          return (
            <div key={metric.key} className={`pq-review-kpi is-${tone}`}>
              <dt>{metric.label}</dt>
              <dd className="tabular-nums">
                {val == null ? (
                  <span className="pq-review-kpi-na">未统计</span>
                ) : (
                  <>
                    <strong>{val.toLocaleString()}</strong>
                    <span>{metric.unit}</span>
                  </>
                )}
              </dd>
            </div>
          );
        })}
      </dl>

      {/* 无单价 & 未绑定精美分区表格 */}
      <div className="pq-review-tables-wrap">
        <div className="pq-review-tables-bar">
          <span className="pq-review-tables-title">
            异常明细清单
            <span className="pq-review-tables-count tabular-nums">
              无单价 {noPriceRows.length} 人 · 未绑定 {unboundRows.length} 人
              {hasRosterCheckArray ? ` · 名单核对 ${rosterCheckRows.length} 人` : ''}
            </span>
          </span>
          {totalDetailRows > 0 && (
            <button
              type="button"
              className="wbx-btn wbx-btn--sm wbx-btn--ghost"
              onClick={() => void triggerCopy('all', allDetailText)}
            >
              {copiedScope === 'all' ? (
                <Check size={12.5} className="text-[var(--wbx-success)]" aria-hidden="true" />
              ) : (
                <Copy size={12.5} aria-hidden="true" />
              )}
              <span>{copiedScope === 'all' ? '已复制全部' : '复制全部明细'}</span>
            </button>
          )}
        </div>

        {totalDetailRows > 0 ? (
          <div className="pq-review-sections">
            {noPriceRows.length > 0 && (
              <div className="pq-review-subtable">
                <div className="pq-review-subtable-head">
                  <span className="pq-review-subtable-label is-warn">
                    <Tag size={12.5} aria-hidden="true" />
                    <span>蓝橙无单价明细</span>
                    <em className="tabular-nums">{noPriceRows.length}</em>
                  </span>
                  <button
                    type="button"
                    className="pq-review-copy-mini"
                    onClick={() => void triggerCopy('no_price', noPriceText)}
                  >
                    {copiedScope === 'no_price' ? <Check size={11.5} /> : <Copy size={11.5} />}
                    <span>{copiedScope === 'no_price' ? '已复制' : '复制'}</span>
                  </button>
                </div>
                <div className="pq-review-table-scroll">
                  <table className="pq-review-table">
                    <thead>
                      <tr>
                        <th>团队名称</th>
                        <th>骑手 ID</th>
                        <th>骑手姓名</th>
                        <th>无单价日期</th>
                      </tr>
                    </thead>
                    <tbody>
                      {noPriceRows.map((row, idx) => (
                        <tr key={`np-${idx}`}>
                          <td className="pq-review-td-team" title={row[0] || ''}>{row[0] || '—'}</td>
                          <td className="pq-review-td-mono tabular-nums">{row[1] || '—'}</td>
                          <td className="pq-review-td-name">{row[2] || '—'}</td>
                          <td>
                            <span className="pq-review-tag is-amber">{row[3] || '无单价'}</span>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            )}

            {unboundRows.length > 0 && (
              <div className="pq-review-subtable">
                <div className="pq-review-subtable-head">
                  <span className="pq-review-subtable-label is-danger">
                    <UserX size={12.5} aria-hidden="true" />
                    <span>发薪工具未绑名单</span>
                    <em className="tabular-nums">{unboundRows.length}</em>
                  </span>
                  <button
                    type="button"
                    className="pq-review-copy-mini"
                    onClick={() => void triggerCopy('unbound', unboundText)}
                  >
                    {copiedScope === 'unbound' ? <Check size={11.5} /> : <Copy size={11.5} />}
                    <span>{copiedScope === 'unbound' ? '已复制' : '复制'}</span>
                  </button>
                </div>
                <div className="pq-review-table-scroll">
                  <table className="pq-review-table">
                    <thead>
                      <tr>
                        <th>团队名称</th>
                        <th>骑手 ID</th>
                        <th>骑手姓名</th>
                        <th>绑定情况</th>
                      </tr>
                    </thead>
                    <tbody>
                      {unboundRows.map((row, idx) => (
                        <tr key={`ub-${idx}`}>
                          <td className="pq-review-td-team" title={row[0] || ''}>{row[0] || '—'}</td>
                          <td className="pq-review-td-mono tabular-nums">{row[1] || '—'}</td>
                          <td className="pq-review-td-name">{row[2] || '—'}</td>
                          <td>
                            <span className="pq-review-tag is-rose">{row[3] || '未绑定'}</span>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            )}

            {rosterCheckRows.length > 0 && (
              <div className="pq-review-subtable">
                <div className="pq-review-subtable-head">
                  <span className="pq-review-subtable-label is-warn">
                    <UserCheck size={12.5} aria-hidden="true" />
                    <span>名单核对（缺失人员）</span>
                    <em className="tabular-nums">{rosterCheckRows.length}</em>
                  </span>
                  <button
                    type="button"
                    className="pq-review-copy-mini"
                    onClick={() => void triggerCopy('roster_check', rosterCheckText)}
                  >
                    {copiedScope === 'roster_check' ? <Check size={11.5} /> : <Copy size={11.5} />}
                    <span>{copiedScope === 'roster_check' ? '已复制' : '复制'}</span>
                  </button>
                </div>
                <div className="pq-review-table-scroll">
                  <table className="pq-review-table">
                    <thead>
                      <tr>
                        <th>团队名称</th>
                        <th>申请骑手 ID</th>
                        <th>骑手姓名</th>
                        <th>正确骑手 ID</th>
                        <th>核对结果</th>
                      </tr>
                    </thead>
                    <tbody>
                      {rosterCheckRows.map((row, idx) => {
                        const isIdError = String(row[4] || '').includes('错误');
                        return (
                          <tr key={`rc-${idx}`}>
                            <td className="pq-review-td-team" title={row[0] || ''}>{row[0] || '—'}</td>
                            <td
                              className="pq-review-td-mono tabular-nums"
                              style={isIdError ? { textDecoration: 'line-through', color: 'var(--wbx-text-muted)' } : undefined}
                            >
                              {row[1] || '—'}
                            </td>
                            <td className="pq-review-td-name">{row[2] || '—'}</td>
                            <td
                              className="pq-review-td-mono tabular-nums"
                              style={isIdError ? { fontWeight: 600, color: 'var(--wbx-primary)' } : undefined}
                            >
                              {row[3] || '—'}
                            </td>
                            <td>
                              <span className={`pq-review-tag ${isIdError ? 'is-rose' : 'is-amber'}`}>
                                {row[4] || '周期内无单量'}
                              </span>
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              </div>
            )}
          </div>
        ) : legacyMissingDetails ? (
          <p className="pq-review-muted">历史批次未在界面缓存明细，请查看原批次附表工作簿。</p>
        ) : (
          <div className="pq-review-clean-box">
            <CheckCircle2 size={15} aria-hidden="true" />
            <span>本批次无单价记录与未绑定记录均为 0 条，可直接核对金额。</span>
          </div>
        )}
      </div>

      {/* 仅展示除无单价/未绑定外的其他紧凑告警（如重复行、导出异常） */}
      {extraIssues.length > 0 && (
        <ul className="pq-review-extra-issues">
          {extraIssues.map(issue => (
            <li key={issue.code}>
              <ShieldAlert size={13.5} aria-hidden="true" />
              <div>
                <strong>
                  {issue.label}
                  {issue.count != null ? `（${issue.count}）` : ''}
                </strong>
                {issue.location && <span className="pq-review-extra-loc">{issue.location}</span>}
                {issue.rows && issue.rows.length > 0 && (
                  <details className="pq-review-extra-rows">
                    <summary>查看重复行位置（{issue.rows.length} 处）</summary>
                    <ul>
                      {issue.rows.map(row => (
                        <li key={row.row}>第 {row.row} 行与第 {row.same_as} 行相同</li>
                      ))}
                    </ul>
                  </details>
                )}
              </div>
            </li>
          ))}
        </ul>
      )}

      {/* 数据重刷变更追溯记录 */}
      {refreshHistory.length > 0 && (
        <div className="pq-review-block" style={{ marginTop: 14 }}>
          <div className="pq-review-block-head">
            <div className="pq-review-block-title">
              <History size={14} aria-hidden="true" />
              <span>数据重刷变更记录（共 {refreshHistory.length} 次）</span>
            </div>
          </div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
            {refreshHistory.map((item, idx) => {
              const seq = refreshHistory.length - idx;
              const targets = Array.isArray(item.targets) ? item.targets : [];
              const hasPrice = Boolean(item.price);
              const hasBinding = Boolean(item.binding);
              const priceRiders = Array.isArray(item.price?.changed_riders) ? item.price!.changed_riders! : [];
              const bindingRiders = Array.isArray(item.binding?.changed_bindings) ? item.binding!.changed_bindings! : [];
              const copyKey = `refresh_${item.run_id || idx}`;

              const handleCopyEntry = async () => {
                const blocks: string[] = [];
                if (priceRiders.length > 0) {
                  blocks.push(
                    buildSectionText(
                      `第 ${seq} 次数据重刷 · 单价变动`,
                      ['团队名称', '骑手ID', '骑手姓名', '变动类型', '原单价', '新单价'],
                      priceRiders.map(r => [
                        String(r.team || ''),
                        String(r.rider_id || ''),
                        String(r.rider_name || ''),
                        String(r.change_type || ''),
                        String(r.old_price ?? ''),
                        String(r.new_price ?? ''),
                      ]),
                    ),
                  );
                }
                if (bindingRiders.length > 0) {
                  blocks.push(
                    buildSectionText(
                      `第 ${seq} 次数据重刷 · 支付绑定变动`,
                      ['团队名称', '骑手ID', '骑手姓名', '原绑定状态', '新绑定状态'],
                      bindingRiders.map(r => [
                        String(r.team || ''),
                        String(r.rider_id || ''),
                        String(r.rider_name || ''),
                        String(r.old_status || ''),
                        String(r.new_status || ''),
                      ]),
                    ),
                  );
                }
                if (!blocks.length) return;
                const ok = await copyTextToClipboard(blocks.join('\n\n'));
                if (ok) {
                  setCopiedScope(copyKey);
                  window.setTimeout(() => setCopiedScope(prev => (prev === copyKey ? null : prev)), 1800);
                }
              };

              return (
                <div
                  key={item.run_id || idx}
                  className="pq-post-run-card"
                  style={{ margin: 0, padding: '12px 14px' }}
                >
                  <div className="pq-post-run-head" style={{ marginBottom: 8 }}>
                    <div className="pq-post-run-title" style={{ gap: 6, flexWrap: 'wrap' }}>
                      <span className="pq-review-tag is-blue">#{seq}</span>
                      <strong>数据重刷</strong>
                      {targets.includes('price') && (
                        <span className="pq-review-tag is-amber">
                          <Tag size={10.5} style={{ marginRight: 3, display: 'inline' }} />
                          单价重刷
                        </span>
                      )}
                      {targets.includes('binding') && (
                        <span className="pq-review-tag is-green">
                          <UserCheck size={10.5} style={{ marginRight: 3, display: 'inline' }} />
                          支付绑定重刷
                        </span>
                      )}
                    </div>
                    <div className="pq-post-run-meta tabular-nums">
                      {item.time && <span>{formatPayrollDateTime(item.time)}</span>}
                      {typeof item.elapsed_seconds === 'number' && <span>耗时 {item.elapsed_seconds.toFixed(1)}s</span>}
                      {(priceRiders.length > 0 || bindingRiders.length > 0) && (
                        <button
                          type="button"
                          className="pq-review-copy-mini"
                          onClick={() => void handleCopyEntry()}
                        >
                          {copiedScope === copyKey ? <Check size={11.5} /> : <Copy size={11.5} />}
                          <span>{copiedScope === copyKey ? '已复制' : '复制变更'}</span>
                        </button>
                      )}
                    </div>
                  </div>

                  <div className="pq-price-kpis" style={{ marginBottom: priceRiders.length || bindingRiders.length ? 10 : 0 }}>
                    {hasPrice && (
                      <>
                        <div className={`pq-price-kpi${(item.price?.riders_filled ?? 0) > 0 ? ' is-ok' : ''}`}>
                          <span>补齐无单价</span>
                          <strong className="tabular-nums">{item.price?.riders_filled ?? 0} 人</strong>
                        </div>
                        <div className={`pq-price-kpi${(item.price?.riders_adjusted ?? 0) > 0 ? ' is-accent' : ''}`}>
                          <span>调价变更</span>
                          <strong className="tabular-nums">{item.price?.riders_adjusted ?? 0} 人</strong>
                        </div>
                      </>
                    )}
                    {hasBinding && (
                      <>
                        <div className={`pq-price-kpi${(item.binding?.binding_improved ?? 0) > 0 ? ' is-ok' : ''}`}>
                          <span>新增已绑定</span>
                          <strong className="tabular-nums">{item.binding?.binding_improved ?? 0} 人</strong>
                        </div>
                        <div className={`pq-price-kpi${(item.binding?.remaining_unbound ?? 0) > 0 ? ' is-warn' : ' is-ok'}`}>
                          <span>重刷后未绑</span>
                          <strong className="tabular-nums">{item.binding?.remaining_unbound ?? 0} 人</strong>
                        </div>
                      </>
                    )}
                  </div>

                  {bindingRiders.length > 0 && (
                    <div className="pq-price-changes" style={{ marginBottom: priceRiders.length ? 8 : 0 }}>
                      <div className="pq-price-changes-head">
                        <span>支付绑定状态变动（{item.binding?.changed_bindings_total ?? bindingRiders.length} 人）</span>
                      </div>
                      <div className="pq-review-table-scroll">
                        <table className="pq-review-table">
                          <thead>
                            <tr>
                              <th>团队名称</th>
                              <th>骑手 ID</th>
                              <th>骑手姓名</th>
                              <th>绑定状态变化</th>
                            </tr>
                          </thead>
                          <tbody>
                            {bindingRiders.map((row, rIdx) => (
                              <tr key={`b-${row.rider_id}-${rIdx}`}>
                                <td className="pq-review-td-team" title={row.team}>{row.team || '—'}</td>
                                <td className="pq-review-td-mono tabular-nums">{row.rider_id || '—'}</td>
                                <td className="pq-review-td-name">{row.rider_name || '—'}</td>
                                <td className="pq-price-delta">
                                  <span className="is-old">{row.old_status || '未绑定'}</span>
                                  <ArrowRight size={11} aria-hidden="true" />
                                  <span className="is-new">{row.new_status || '—'}</span>
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    </div>
                  )}

                  {priceRiders.length > 0 && (
                    <div className="pq-price-changes">
                      <div className="pq-price-changes-head">
                        <span>单价变动明细（{item.price?.changed_riders_total ?? priceRiders.length} 人）</span>
                      </div>
                      <div className="pq-review-table-scroll">
                        <table className="pq-review-table">
                          <thead>
                            <tr>
                              <th>团队名称</th>
                              <th>骑手 ID</th>
                              <th>骑手姓名</th>
                              <th>类型</th>
                              <th>单价变化</th>
                            </tr>
                          </thead>
                          <tbody>
                            {priceRiders.map((row, rIdx) => (
                              <tr key={`p-${row.rider_id}-${rIdx}`}>
                                <td className="pq-review-td-team" title={row.team}>{row.team || '—'}</td>
                                <td className="pq-review-td-mono tabular-nums">{row.rider_id || '—'}</td>
                                <td className="pq-review-td-name">{row.rider_name || '—'}</td>
                                <td>
                                  <span className={`pq-review-tag ${row.change_type === '补齐' ? 'is-green' : 'is-blue'}`}>
                                    {row.change_type || '调整'}
                                  </span>
                                </td>
                                <td className="pq-price-delta tabular-nums">
                                  <span className="is-old">{row.old_price}</span>
                                  <ArrowRight size={11} aria-hidden="true" />
                                  <span className="is-new">{row.new_price}</span>
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    </div>
                  )}

                  {priceRiders.length === 0 && bindingRiders.length === 0 && (
                    <div className="pq-price-unchanged" style={{ marginTop: 6 }}>
                      <RefreshCw size={12.5} aria-hidden="true" />
                      <span>本次核对单价与绑定状态均无变动。</span>
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      )}

      {review.export_error && (
        <p className="wb-error" role="alert">
          {review.export_error}
        </p>
      )}
    </section>
  );
}
