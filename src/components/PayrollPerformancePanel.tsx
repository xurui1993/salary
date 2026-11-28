import React from 'react';

export interface PayrollPerformance {
  preparation_seconds?: number; integrity_seconds?: number; elapsed_seconds?: number; queue_seconds?: number;
  sampled_process_peak_rss_bytes?: number; stages?: Record<string, number>;
  upload?: { server_seconds?: number; extraction_seconds?: number; indexing_seconds?: number };
  source_cache?: { hits: number; misses: number; retained_bytes: number; limit_bytes: number };
}
const CORE_PHASES: [string, string][] = [
  ['phase:applications', '解析申请名单'],
  ['phase:source_loading', '加载业务资料'],
  ['phase:matching', '明细匹配与写入'],
  ['phase:aggregation', '汇总单量与扣款'],
  ['phase:formatting', '整理公式与格式'],
  ['phase:saving', '封装保存工作簿'],
];
export function PayrollPerformancePanel({value}: {value?: PayrollPerformance}) {
  if (!value) return null;
  const stageRows = CORE_PHASES
    .map(([key, label]) => [label, value.stages?.[key]] as const)
    .filter(([, sec]) => typeof sec === 'number' && sec >= 0.05);
  return (
    <details className="wb-performance" aria-label="薪资核算耗时分析">
      <summary>核算耗时概览</summary>
      <dl>
        {typeof value.elapsed_seconds === 'number' && (
          <div className="wb-row wb-space">
            <dt className="font-medium">核算总耗时</dt>
            <dd className="font-medium">{Number(value.elapsed_seconds).toFixed(1)} 秒</dd>
          </div>
        )}
        {typeof value.preparation_seconds === 'number' && value.preparation_seconds >= 0.1 && (
          <div className="wb-row wb-space">
            <dt>资料准备</dt>
            <dd>{Number(value.preparation_seconds).toFixed(1)} 秒</dd>
          </div>
        )}
        {stageRows.map(([label, seconds]) => (
          <div className="wb-row wb-space" key={label}>
            <dt>{label}</dt>
            <dd>{Number(seconds).toFixed(1)} 秒</dd>
          </div>
        ))}
      </dl>
    </details>
  );
}
