"""配置管理 — JSON 配置文件 + 原子写入 + 热重载。"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger("msbot.config")

DEFAULTS: dict[str, Any] = {
    "super_admins": [],
    "disabled_plugins": [],
    "notify_group_id": [],
    "group_filter_mode": 0,
    "group_filter_list": [],
    "log_filtered": 0,
    "reconnect_delay": 5.0,
    "max_concurrent_messages": 32,
    "log_retention_days": 7,
}


def _normalize_list(val: Any) -> list[str]:
    if isinstance(val, list):
        return [str(x) for x in val if x is not None and str(x) != ""]
    if isinstance(val, (str, int)):
        s = str(val).strip()
        return [s] if s else []
    return []


def _safe_int(val: Any, default: int) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _safe_float(val: Any, default: float) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


@dataclass
class BotConfig:
    """Bot 配置管理。"""

    super_admins: list[str] = field(default_factory=list)
    disabled_plugins: list[str] = field(default_factory=list)
    notify_group_id: list[str] = field(default_factory=list)
    group_filter_mode: int = 0
    group_filter_list: list[str] = field(default_factory=list)
    log_filtered: int = 0          # 0=静默, 1=打印被过滤的消息
    reconnect_delay: float = 5.0
    max_concurrent_messages: int = 32
    log_retention_days: int = 7

    _path: Path = field(default=Path("config/bot.json"), repr=False, init=False, compare=False)
    _extra: dict[str, Any] = field(default_factory=dict, repr=False, init=False, compare=False)

    # === 加载/保存 ===

    @classmethod
    def load(cls, path: str | Path = "config/bot.json") -> BotConfig:
        """从 JSON 文件加载。不存在则创建默认；损坏或非 JSON 对象则安全回退默认值。"""
        p = Path(path)
        raw: dict[str, Any] = {}

        if p.exists():
            try:
                parsed = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    raw = parsed
                    logger.info("配置已加载: %s", p)
                else:
                    logger.error("配置根节点不是 JSON 对象 (%s)，使用默认值", p)
            except Exception:
                logger.exception("配置加载失败: %s，使用默认值", p)
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(DEFAULTS, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, p)
            logger.info("已创建默认配置: %s", p)

        return cls._from_dict(raw, p)

    def save(self) -> None:
        """原子保存到文件，保留 JSON 中的额外字段。"""
        data = {**self._extra, **self._to_dict()}
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            os.replace(tmp, self._path)
            logger.debug("配置已保存: %s", self._path)
        except Exception:
            logger.exception("配置保存失败: %s", self._path)

    def reload(self) -> None:
        """热重载：重新读取文件。"""
        if not self._path.exists():
            logger.warning("配置文件不存在: %s", self._path)
            return
        try:
            parsed = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception:
            logger.exception("配置重载失败: %s", self._path)
            return

        if not isinstance(parsed, dict):
            logger.error("配置重载失败（根节点非 JSON 对象）: %s", self._path)
            return

        self._apply(parsed)
        logger.info("配置已重载")

    # === 查询 ===

    def is_super_admin(self, user_id: str) -> bool:
        return str(user_id) in self.super_admins

    def is_plugin_disabled(self, plugin_name: str) -> bool:
        return plugin_name in self.disabled_plugins

    def should_listen(self, group_id: str) -> bool:
        """mode=0 全部, mode=1 白名单, mode=2 黑名单。"""
        gid = str(group_id)
        if self.group_filter_mode == 0:
            return True
        if self.group_filter_mode == 1:
            return gid in self.group_filter_list
        if self.group_filter_mode == 2:
            return gid not in self.group_filter_list
        return True

    # === 列表操作（自动保存）===

    def add_filter_group(self, group_id: str) -> bool:
        gid = str(group_id)
        if gid not in self.group_filter_list:
            self.group_filter_list.append(gid)
            self.save()
            return True
        return False

    def remove_filter_group(self, group_id: str) -> bool:
        gid = str(group_id)
        if gid in self.group_filter_list:
            self.group_filter_list.remove(gid)
            self.save()
            return True
        return False

    def add_notify_group(self, group_id: str) -> bool:
        gid = str(group_id)
        if gid not in self.notify_group_id:
            self.notify_group_id.append(gid)
            self.save()
            return True
        return False

    def remove_notify_group(self, group_id: str) -> bool:
        gid = str(group_id)
        if gid in self.notify_group_id:
            self.notify_group_id.remove(gid)
            self.save()
            return True
        return False

    # === 内部 ===

    def _to_dict(self) -> dict[str, Any]:
        return {
            "super_admins": self.super_admins,
            "disabled_plugins": self.disabled_plugins,
            "notify_group_id": self.notify_group_id,
            "group_filter_mode": self.group_filter_mode,
            "group_filter_list": self.group_filter_list,
            "log_filtered": self.log_filtered,
            "reconnect_delay": self.reconnect_delay,
            "max_concurrent_messages": self.max_concurrent_messages,
            "log_retention_days": self.log_retention_days,
        }

    def _apply(self, raw: dict[str, Any]) -> None:
        merged = {**DEFAULTS, **raw}
        self.super_admins = _normalize_list(merged.get("super_admins", []))
        self.disabled_plugins = _normalize_list(merged.get("disabled_plugins", []))
        self.notify_group_id = _normalize_list(merged.get("notify_group_id", []))
        self.group_filter_mode = _safe_int(merged.get("group_filter_mode", 0), 0)
        self.group_filter_list = _normalize_list(merged.get("group_filter_list", []))
        self.log_filtered = _safe_int(merged.get("log_filtered", 0), 0)
        self.reconnect_delay = max(0.5, _safe_float(merged.get("reconnect_delay", 5.0), 5.0))
        self.max_concurrent_messages = max(1, _safe_int(merged.get("max_concurrent_messages", 32), 32))
        self.log_retention_days = max(1, _safe_int(merged.get("log_retention_days", 7), 7))
        known = set(DEFAULTS.keys())
        self._extra = {k: v for k, v in raw.items() if k not in known}

    @classmethod
    def _from_dict(cls, raw: dict[str, Any], path: Path) -> BotConfig:
        cfg = cls()
        cfg._path = path
        cfg._apply(raw)
        return cfg
