"""Fast anti-rollback regression guard for critical optimizations and features.

Invoked automatically by `.git/hooks/pre-commit` and `.git/hooks/pre-push`
(and runnable manually via `python scripts/verify_no_rollback.py`) to block
accidental snapshot overwrites that previously wiped committed optimizations.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# (relative_path, required_substrings, feature_description)
REQUIRED_GUARDS: list[tuple[str, tuple[str, ...], str]] = [
    (
        "backend/followup_fast_io.py",
        ("generate_abnormal_followup_fast", "build_followup_summaries_fast", "CalamineWorkbook"),
        "异常骑手跟进流式读写与多城汇总加速引擎 (followup_fast_io)",
    ),
    (
        "backend/abnormal_followup.py",
        ("generate_abnormal_followup_fast", "build_followup_summaries_fast"),
        "异常骑手跟进接入流式引擎 (abnormal_followup -> followup_fast_io)",
    ),
    (
        "backend/payroll_fast_sheets.py",
        ("DeferredDeliveryWriter", "fast_read_excel_str_df"),
        "兼职核算百万行配送单流式 OOXML 注入与快速读表模块 (payroll_fast_sheets)",
    ),
    (
        "backend/fengshen_processor.py",
        ("DeferredDeliveryWriter", "fast_read_excel_str_df", "style_applier"),
        "兼职核算引擎接入流式写入与样式缓存优化 (fengshen_processor)",
    ),
    (
        "backend/tasks.py",
        ("_payroll_subprocess_worker", "payroll-calc-worker"),
        "兼职薪资核算独立子进程隔离执行 (tasks._payroll_subprocess_worker)",
    ),
    (
        "backend/batch_detail.py",
        ("MAX_BATCH_TEAMS = 45", "_collect_account"),
        "骑手支付绑定单遍切城合并查询与 45 团队分批提速 (batch_detail)",
    ),
    (
        "backend/binding_summary.py",
        ("_scan_and_cache_shared",),
        "骑手支付绑定商翼全量表缓存复用优化 (binding_summary)",
    ),
    (
        "backend/station_directory.py",
        ("station_directory_cache.json", "_load_disk_state", "_save_disk_state"),
        "扣款配置站点目录按会话持久化落盘与 409 繁忙保活 (station_directory)",
    ),
    (
        "backend/fengshen_http_auth.py",
        ("EXPORT_SMS_URL", "load_phone", "save_phone"),
        "风神导出校验与登录失效自动发送短信验证码 (fengshen_http_auth)",
    ),
    (
        "backend/order_pipeline.py",
        ("parquet",),
        "问题单采集与 Parquet 缓存管线优化 (order_pipeline, b43f951)",
    ),
    (
        "src/lib/authPreflight.ts",
        ("detail", "AUTH_PREFLIGHT_REQUIRED"),
        "前端 409 平台认证预检解包修复 (authPreflight)",
    ),
]


def main() -> int:
    failures: list[str] = []
    for rel_path, markers, desc in REQUIRED_GUARDS:
        path = ROOT / rel_path
        if not path.is_file():
            failures.append(f"  - 缺失关键文件 [{rel_path}]：{desc}")
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except Exception as exc:
            failures.append(f"  - 无法读取 [{rel_path}]：{exc}")
            continue
        missing = [m for m in markers if m not in content]
        if missing:
            failures.append(f"  - 关键优化特征丢失 [{rel_path}] ({desc})，缺少标识：{', '.join(missing)}")

    if failures:
        sys.stderr.write("\n[防回滚拦截] 检测到关键性能优化或核心功能代码被覆盖/回退，已阻止本次提交或推送：\n")
        sys.stderr.write("\n".join(failures) + "\n")
        sys.stderr.write("请先通过 `git diff` 核对变更；如确需重构对应模块，请同步更新 scripts/verify_no_rollback.py。\n\n")
        return 1

    print("[防回滚校验通过] 全部 11 项核心性能优化与关键特性均完整在位。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
