import React, { useMemo, useState } from 'react';
import { AlertTriangle, Check, CheckCircle2, Copy, ShieldAlert, Tag, UserX } from 'lucide-react';
import { copyTextToClipboard } from '../lib/payrollQueue';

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
}

function buildSectionText(title: string, headers: string[], rows: string[][]): string {
  if (!rows.length) return '';
  return [
    `【${title}（${rows.length} 条）】`,
    headers.join('\t'),
    ...rows.map(row => row.map(cell => String(cell ?? '').replace(/[\r\n\t]+/g, ' ').trim()).join('\t')),
  ].join('\n');
}

function buildExceptionDetailText(noPriceRows: string[][], unboundRows: string[][]): string {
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
  return text.includes('已绑定') || text.includes('已签约');
}

export function filterUnboundRows(rows?: string[][] | null): string[][] {
  if (!Array.isArray(rows)) return [];
  return rows.filter(row => !isBoundStatus(row?.[3]));
}

export function PayrollReviewSummary({ review }: { review?: PayrollReview }) {
  const [copiedScope, setCopiedScope] = useState<'all' | 'no_price' | 'unbound' | null>(null);

  const hasNoPriceArray = Array.isArray(review?.no_price_details);
  const noPriceRows = hasNoPriceArray ? review!.no_price_details! : [];
  const hasUnboundArray = Array.isArray(review?.unbound_details);
  const rawUnboundRows = hasUnboundArray ? review!.unbound_details! : [];
  const unboundRows = useMemo(() => filterUnboundRows(rawUnboundRows), [rawUnboundRows]);
  const hasDetailArrays = hasNoPriceArray || hasUnboundArray;

  const allDetailText = useMemo(
    () => buildExceptionDetailText(noPriceRows, unboundRows),
    [noPriceRows, unboundRows],
  );
  const noPriceText = useMemo(
    () => buildSectionText('蓝橙无单价明细', ['团队名称', '骑手ID', '骑手姓名', '蓝橙无单价日期'], noPriceRows),
    [noPriceRows],
  );
  const unboundText = useMemo(
    () => buildSectionText('发薪工具未绑名单', ['团队名称', '骑手ID', '骑手姓名', '绑定情况'], unboundRows),
    [unboundRows],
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
  const totalDetailRows = noPriceRows.length + unboundRows.length;
  const extraIssues = (review.issues || []).filter(issue => !isRedundantIssue(issue));
  const alertCount = (noPriceRows.length > 0 ? 1 : 0) + (unboundRows.length > 0 ? 1 : 0) + extraIssues.length;

  const triggerCopy = async (scope: 'all' | 'no_price' | 'unbound', text: string) => {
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

      {review.export_error && (
        <p className="wb-error" role="alert">
          {review.export_error}
        </p>
      )}
    </section>
  );
}
