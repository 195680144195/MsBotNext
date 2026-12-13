"""消息上下文 — 多平台协议无关的消息数据结构与统一回复接口。"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from core.events import EventBus
    from core.protocol import ProtocolAdapter

logger = logging.getLogger("msbot.context")


class SourceType(Enum):
    """消息来源类型。"""

    GROUP = "group"
    PRIVATE = "private"
    CHANNEL = "channel"
    UNKNOWN = "unknown"


@dataclass
class MessageContext:
    """协议无关的消息上下文。

    所有协议适配器统一产出此结构，插件通过此结构接收、查询扩展能力并回复消息。
    """

    # === 消息源 ===
    source_type: SourceType = SourceType.UNKNOWN
    source_id: str = ""  # 群号 / 用户ID / 频道ID
    user_id: str = ""  # 发送者ID
    user_name: str = ""  # 发送者昵称

    # === 消息内容 ===
    message_id: str = ""  # 平台消息ID
    raw_message: str = ""  # 原始文本（CQ码 / Markdown / 纯文本）
    content: dict[str, Any] = field(default_factory=dict)  # 结构化内容（协议特有）

    # === 元数据 ===
    timestamp: float = 0.0
    protocol_name: str = ""  # "onebot11", "qq_official" 等
    post_type: str = "message"  # message / notice / request / meta_event

    # === 内部引用（Bot 注入，插件不应直接构造）===
    _protocol: Any = field(default=None, repr=False)
    _event_bus: Any = field(default=None, repr=False)
    _sender: str = field(default="", repr=False)  # 当前处理此消息的插件名

    # === 便捷属性 ===

    @property
    def is_group(self) -> bool:
        return self.source_type == SourceType.GROUP

    @property
    def is_private(self) -> bool:
        return self.source_type == SourceType.PRIVATE

    @property
    def self_id(self) -> str:
        """获取当前机器人自身 ID（优先协议缓存，其次事件负载）。"""
        if self._protocol is not None:
            sid = getattr(self._protocol, "self_id", "")
            if sid:
                return str(sid)
        return str(self.content.get("self_id") or "")

    # === 协议扩展访问 ===

    def has_extension(self, name: str) -> bool:
        """当前协议是否注册了指定扩展能力（例如 'forward'）。"""
        if self._protocol is None or not hasattr(self._protocol, "has_extension"):
            return False
        return bool(self._protocol.has_extension(name))

    def get_extension(self, name: str) -> Optional[Any]:
        """获取当前协议注册的扩展对象；不支持则返回 None。"""
        if self._protocol is None or not hasattr(self._protocol, "get_extension"):
            return None
        return self._protocol.get_extension(name)

    # === 回复方法 ===

    async def reply(self, message: str, **kwargs: Any) -> Any:
        """自动路由回复：群消息回群，私聊回私聊；无目标或协议不可用时安全返回 None。"""
        if self._protocol is None:
            return None
        kwargs["_sender"] = self._sender
        if self.is_group:
            if not self.source_id:
                logger.warning("无法回复群消息：缺少 source_id")
                return None
            return await self._protocol.send_group_message(self.source_id, message, **kwargs)
        if self.is_private:
            target_uid = self.user_id or self.source_id
            if not target_uid:
                logger.warning("无法回复私聊消息：缺少 user_id")
                return None
            return await self._protocol.send_private_message(target_uid, message, **kwargs)
        logger.warning("不支持自动回复的消息来源类型: %s", self.source_type)
        return None

    async def reply_group(self, group_id: str, message: str, **kwargs: Any) -> Any:
        """强制回复到指定群。"""
        if self._protocol is None or not group_id:
            return None
        kwargs["_sender"] = self._sender
        return await self._protocol.send_group_message(group_id, message, **kwargs)

    async def reply_private(self, user_id: str, message: str, **kwargs: Any) -> Any:
        """强制私聊回复。"""
        if self._protocol is None or not user_id:
            return None
        kwargs["_sender"] = self._sender
        return await self._protocol.send_private_message(user_id, message, **kwargs)

    async def reply_forward(
        self,
        nodes: list[Any],
        *,
        fallback_sep: str = "\n\n────────────\n\n",
    ) -> Any:
        """多平台安全的合并转发回复：若当前协议注册了 'forward' 扩展则走扩展，否则自动降级为纯文本回复。"""
        if not nodes:
            return None
        ext = self.get_extension("forward")
        if ext is not None and hasattr(ext, "reply_forward"):
            return await ext.reply_forward(self, nodes, fallback_sep=fallback_sep)
        # 平台不支持合并转发时统一降级拼接纯文本
        parts: list[str] = []
        for item in nodes:
            if isinstance(item, dict):
                content = item.get("data", {}).get("content") or item.get("content", "")
                if content:
                    parts.append(str(content))
            elif item:
                parts.append(str(item))
        if parts:
            return await self.reply(fallback_sep.join(parts))
        return None

    # === 显示 ===

    def __str__(self) -> str:
        source = f"[群:{self.source_id}]" if self.is_group else f"[私:{self.user_id}]"
        name = self.user_name or self.user_id or "?"
        text = self.raw_message[:50] if self.raw_message else str(self.content)[:50]
        return f"{source} {name}: {text}"

    def get(self, key: str, default: Any = None) -> Any:
        """dict-like 访问（仅公开字段）。"""
        if key.startswith("_"):
            return default
        return getattr(self, key, default)
