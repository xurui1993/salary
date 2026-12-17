import React, { useMemo, useState } from 'react';
import { Check, Copy } from 'lucide-react';
import { copyTextToClipboard } from '../lib/payrollQueue';

export interface PayrollReview {
  version: number;
  status: 'pending_review';
  batch_id: string;
  city?: string;
  start?: string;
  end?: string;
  metrics: {key:string;label:string;value:number|null;unit:string;note:string}[];
  issues: {code:string;label:string;count?:number;location?:string;rows?:{row:number;same_as:number}[]}[];
  sources: {kind:string;label:string;status:string;files:{name:string;sha256?:string}[]}[];
  template: {name:string;sha256?:string};
  deduction_version?: string;
  input_check: string;
  money_check: string;
  export_error?: string;
  no_price_details?: string[][];
  unbound_details?: string[][];
}

function buildExceptionDetailText(noPriceRows: string[][], unboundRows: string[][]): string {
  const sections: string[] = [];
  if (noPriceRows.length > 0) {
    const lines = [
      `【蓝橙无单价明细（${noPriceRows.length} 条）】`,
      ['团队名称', '骑手ID', '骑手姓名', '蓝橙无单价日期'].join('\t'),
      ...noPriceRows.map(row => row.map(cell => String(cell ?? '').replace(/[\r\n\t]+/g, ' ').trim()).join('\t')),
    ];
    sections.push(lines.join('\n'));
  }
  if (unboundRows.length > 0) {
    const lines = [
      `【发薪工具未绑名单（${unboundRows.length} 条）】`,
      ['团队名称', '骑手ID', '骑手姓名', '绑定情况'].join('\t'),
      ...unboundRows.map(row => row.map(cell => String(cell ?? '').replace(/[\r\n\t]+/g, ' ').trim()).join('\t')),
    ];
    sections.push(lines.join('\n'));
  }
  return sections.join('\n\n');
}

export function PayrollReviewSummary({review}: {review?:PayrollReview}) {
  const [copiedDetails, setCopiedDetails] = useState(false);

  const noPriceRows = Array.isArray(review?.no_price_details) ? review.no_price_details : [];
  const unboundRows = Array.isArray(review?.unbound_details) ? review.unbound_details : [];
  const hasDetailArrays = Array.isArray(review?.no_price_details) || Array.isArray(review?.unbound_details);
  const detailText = useMemo(
    () => buildExceptionDetailText(noPriceRows, unboundRows),
    [noPriceRows, unboundRows],
  );

  if(!review)return <section className="wb-review-summary" aria-label="核算业务复核"><h3>待人工复核</h3><p className="wb-muted">本批次未保存统一复核摘要，请查看原工作簿与资料清单。未统计不代表零异常。</p></section>;
  const primary=new Set(['applicants','no_price','unbound','intercepted']);
  const noPriceMetric = review.metrics.find(m => m.key === 'no_price')?.value ?? 0;
  const unboundMetric = review.metrics.find(m => m.key === 'unbound')?.value ?? 0;
  const legacyMissingDetails = !hasDetailArrays && ((noPriceMetric ?? 0) > 0 || (unboundMetric ?? 0) > 0);
  const totalDetailRows = noPriceRows.length + unboundRows.length;

  const handleCopyDetails = async () => {
    if (!detailText) return;
    const ok = await copyTextToClipboard(detailText);
    if (ok) {
      setCopiedDetails(true);
      window.setTimeout(() => setCopiedDetails(false), 1800);
    }
  };

  return <section className="wb-review-summary" aria-label="核算业务复核">
    <header><h3>已生成 · 待人工复核</h3><span>{review.issues.length?`${review.issues.length} 项需核对`:'仍需核对金额与业务范围'}</span></header>
    {review.city&&<p className="wb-muted">{review.city} · {review.start} 至 {review.end} · 批次 {review.batch_id.slice(0,8).toUpperCase()}</p>}
    <dl className="wb-review-metrics">{review.metrics.filter(metric=>primary.has(metric.key)).map(metric=><div key={metric.key}><dt>{metric.label}</dt><dd>{metric.value==null?'未统计':`${metric.value.toLocaleString()} ${metric.unit}`}</dd></div>)}</dl>

    <div className="pq-review-details-box">
      <div className="pq-review-details-head">
        <span className="pq-review-details-title">
          无单价 & 未绑定明细（无单价 {noPriceRows.length} 条 · 未绑定 {unboundRows.length} 条）
        </span>
        <button
          type="button"
          className="wbx-btn wbx-btn--sm wbx-btn--ghost"
          disabled={!detailText}
          onClick={() => void handleCopyDetails()}
        >
          {copiedDetails ? <Check size={12.5} className="text-[var(--wbx-success)]" aria-hidden="true" /> : <Copy size={12.5} aria-hidden="true" />}
          <span>{copiedDetails ? '已复制明细' : '复制全部明细'}</span>
        </button>
      </div>
      {totalDetailRows > 0 ? (
        <textarea
          readOnly
          aria-label="无单价与未绑定记录明细"
          className="pq-review-details-textarea"
          value={detailText}
          rows={Math.min(14, Math.max(5, totalDetailRows + 4))}
          onFocus={e => e.currentTarget.select()}
        />
      ) : legacyMissingDetails ? (
        <p className="wb-muted">历史批次未在界面缓存明细，请查看原批次附表工作簿。</p>
      ) : (
        <p className="wb-muted">本批次无单价记录与未绑定记录均为 0 条。</p>
      )}
    </div>

    {review.issues.length>0&&<ul className="wb-review-issues">{review.issues.map(issue=><li key={issue.code}><strong>{issue.label}{issue.count!=null?`（${issue.count}）`:''}</strong>{issue.location&&<span>{issue.location}</span>}{issue.rows&&<details><summary>查看重复行位置</summary><ul>{issue.rows.map(row=><li key={row.row}>第 {row.row} 行与第 {row.same_as} 行相同</li>)}</ul></details>}</li>)}</ul>}
    <p className="wb-muted">{review.money_check}</p>
    {review.export_error&&<p className="wb-error" role="alert">{review.export_error}</p>}
    <details className="wb-advanced"><summary>统计口径与来源凭据</summary>
      <dl className="wb-review-definitions">{review.metrics.map(metric=><div key={metric.key}><dt>{metric.label}：{metric.value==null?'未统计':`${metric.value.toLocaleString()} ${metric.unit}`}</dt><dd>{metric.note}</dd></div>)}</dl>
      <p className="wb-muted">{review.input_check}</p>
      <p>申请表：{review.template.name} · 内容标识 {review.template.sha256?.slice(0,12)||'未保存'}</p>
      <p>扣款配置内容标识：{review.deduction_version?.slice(0,12)||'未保存'}</p>
      <ul>{review.sources.map(source=><li key={source.kind}>{source.label} · {source.status==='ready'?'已准备':source.status==='omitted'?'本批次不提供':'状态需核对'}{source.files.map(file=><p key={file.name} className="wb-muted">{file.name} · {file.sha256?.slice(0,12)||'未保存校验值'}</p>)}</li>)}</ul>
    </details>
  </section>;
}
