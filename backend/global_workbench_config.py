"""Centralized host-admin workbench configuration: channel allocation, module visibility, and global naming.

Persisted atomically in JSON so all LAN clients sync channel modes (`personal` vs `shared`),
enabled business modules, navigation labels, and collection dataset card copy in real time.
"""

import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time

from fastapi import HTTPException

from workspace_context import PROJECT_ROOT

PLATFORM_CHANNEL_KEYS = (
    "fengshen",
    "lanorange_mdr",
    "baize",
    "xiaoxiang",
)

PLATFORM_DEFAULT_LABELS = {
    "fengshen": "风神",
    "lanorange_mdr": "新蓝橙",
    "baize": "商翼",
    "xiaoxiang": "小象灯塔",
}

DEFAULT_CHANNEL_MODES = {
    "fengshen": "personal",
    "lanorange_mdr": "personal",
    "baize": "personal",
    "xiaoxiang": "shared",
}

BUSINESS_MODULE_KEYS = ("collection", "reports", "payroll")

DEFAULT_MODULE_PERMISSIONS = {
    "collection": True,
    "reports": True,
    "payroll": True,
}

_CONFIG_LOCK = threading.RLock()
_CONFIG_PATH: Path | None = None
_CACHE: dict | None = None
_CACHE_MTIME_NS: int | None = None
_CACHE_PATH: Path | None = None


def config_path() -> Path:
    if _CONFIG_PATH is not None:
        return _CONFIG_PATH
    env_path = os.environ.get("WORKBENCH_GLOBAL_CONFIG_PATH", "").strip()
    if env_path:
        return Path(env_path)
    return PROJECT_ROOT / "data" / "workbench_global_config.json"


def _clean_str(value, max_len: int, field_label: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise HTTPException(400, f"{field_label}必须是文本")
    cleaned = _CTRL_RE.sub("", value).strip()
    if len(cleaned) > max_len:
        raise HTTPException(400, f"{field_label}长度不能超过 {max_len} 个字符")
    return cleaned


def default_global_config(*, version: int = 1, updated_at: float = 0.0) -> dict:
    return {
        "version": int(version),
        "updated_at": float(updated_at),
        "channel_modes": dict(DEFAULT_CHANNEL_MODES),
        "module_permissions": dict(DEFAULT_MODULE_PERMISSIONS),
        "module_names": {
            "groups": {},
            "items": {},
        },
        "dataset_overrides": {},
    }


def _normalize_config(raw: dict | None) -> dict:
    base = default_global_config(
        version=raw.get("version", 1) if isinstance(raw, dict) and isinstance(raw.get("version"), int) and raw.get("version") >= 1 else 1,
        updated_at=float(raw.get("updated_at", 0.0)) if isinstance(raw, dict) and isinstance(raw.get("updated_at"), (int, float)) else 0.0,
    )
    if not isinstance(raw, dict):
        return base

    raw_channels = raw.get("channel_modes")
    if isinstance(raw_channels, dict):
        for key in PLATFORM_CHANNEL_KEYS:
            val = raw_channels.get(key)
            if val in ("personal", "shared"):
                base["channel_modes"][key] = val

    raw_modules = raw.get("module_permissions")
    if isinstance(raw_modules, dict):
        for key in BUSINESS_MODULE_KEYS:
            if isinstance(raw_modules.get(key), bool):
                base["module_permissions"][key] = raw_modules[key]

    return base


def _clone(cfg: dict) -> dict:
    return {
        "version": cfg["version"],
        "updated_at": cfg["updated_at"],
        "channel_modes": dict(cfg["channel_modes"]),
        "module_permissions": dict(cfg["module_permissions"]),
        "module_names": {
            "groups": dict(cfg["module_names"]["groups"]),
            "items": dict(cfg["module_names"]["items"]),
        },
        "dataset_overrides": {k: dict(v) for k, v in cfg["dataset_overrides"].items()},
    }


def _persist_locked(cfg: dict) -> dict:
    global _CACHE, _CACHE_MTIME_NS, _CACHE_PATH
    target = config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(cfg, ensure_ascii=False, indent=2)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=target.parent, suffix=".tmp", delete=False) as f:
            tmp = Path(f.name)
            f.write(payload)
        os.replace(tmp, target)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
    _CACHE = _clone(cfg)
    _CACHE_PATH = target
    try:
        _CACHE_MTIME_NS = target.stat().st_mtime_ns
    except OSError:
        _CACHE_MTIME_NS = None
    return _clone(cfg)


def get_global_config() -> dict:
    global _CACHE, _CACHE_MTIME_NS, _CACHE_PATH
    with _CONFIG_LOCK:
        target = config_path()
        try:
            st = target.stat()
            mtime_ns = st.st_mtime_ns
        except OSError:
            mtime_ns = None
        if _CACHE is not None and _CACHE_PATH == target and _CACHE_MTIME_NS == mtime_ns:
            return _clone(_CACHE)
        raw = None
        if mtime_ns is not None:
            try:
                raw = json.loads(target.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = None
        normalized = _normalize_config(raw)
        _CACHE = _clone(normalized)
        _CACHE_PATH = target
        _CACHE_MTIME_NS = mtime_ns
        return _clone(normalized)


def update_global_config(patch: dict) -> dict:
    if not isinstance(patch, dict):
        raise HTTPException(400, "全局配置参数必须是 JSON 对象")
    with _CONFIG_LOCK:
        current = get_global_config()
        next_cfg = _clone(current)

        if "channel_modes" in patch:
            raw_channels = patch.get("channel_modes")
            if not isinstance(raw_channels, dict):
                raise HTTPException(400, "通道模式配置格式无效")
            for key, mode in raw_channels.items():
                if key not in PLATFORM_CHANNEL_KEYS:
                    raise HTTPException(400, f"未知平台通道：{key}")
                if mode not in ("personal", "shared"):
                    raise HTTPException(400, f"平台 {key} 的通道模式仅支持 personal 或 shared")
                next_cfg["channel_modes"][key] = mode

        if "module_permissions" in patch:
            raw_modules = patch.get("module_permissions")
            if not isinstance(raw_modules, dict):
                raise HTTPException(400, "业务模块开关格式无效")
            for key, flag in raw_modules.items():
                if key not in BUSINESS_MODULE_KEYS:
                    raise HTTPException(400, f"未知业务模块：{key}")
                if type(flag) is not bool:
                    raise HTTPException(400, f"模块开关 {key} 必须为布尔值")
                next_cfg["module_permissions"][key] = flag

        next_cfg["version"] = current["version"] + 1
        next_cfg["updated_at"] = time.time()
        return _persist_locked(next_cfg)


def reset_global_config(section: str = "all") -> dict:
    if section not in ("all", "channels"):
        raise HTTPException(400, "不支持的还原范围")
    with _CONFIG_LOCK:
        current = get_global_config()
        next_cfg = default_global_config(version=current["version"] + 1, updated_at=time.time())
        return _persist_locked(next_cfg)


def config_version() -> int:
    return int(get_global_config().get("version", 1))


def shared_sources() -> frozenset[str]:
    modes = get_global_config()["channel_modes"]
    return frozenset(key for key in PLATFORM_CHANNEL_KEYS if modes.get(key) == "shared")


def is_shared_source(source: str) -> bool:
    return get_global_config()["channel_modes"].get(source) == "shared"


def module_enabled(module_key: str) -> bool:
    return bool(get_global_config()["module_permissions"].get(module_key, True))


def platform_label(source: str) -> str:
    return PLATFORM_DEFAULT_LABELS.get(source, source)
