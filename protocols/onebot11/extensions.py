"""OneBot11 协议特有扩展 — 合并转发扩展（注册为协议扩展 'forward'）。"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Optional

from core.context import MessageContext

if TYPE_CHECKING:
    from protocols.onebot11.adapter import OneBot11Adapter

logger = logging.getLogger("OneBot11.forward")


class OneBot11ForwardExtension:
    """OneBot11 特有的合并转发能力扩展，供插件通过 protocol.get_extension('forward') 或 ctx.reply_forward() 调用。"""

    def __init__(self, adapter: OneBot11Adapter) -> None:
        self._adapter = adapter

    def make_node(
        self,
        content: str,
        nickname: str = "",
        user_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """构造标准 OneBot11 合并转发节点（默认自动使用协议缓存的 self_id / self_name）。"""
        uid = user_id or self._adapter.self_id or "0"
        nick = nickname or self._adapter.self_name or "Bot"
        return {
            "type": "node",
            "data": {
                "nickname": nick,
                "user_id": str(uid),
                "content": content,
            },
        }

    @staticmethod
    def join_nodes(nodes: list[Any], sep: str = "\n\n────────────\n\n") -> str:
        parts: list[str] = []
        for n in nodes:
            if isinstance(n, dict):
                content = n.get("data", {}).get("content") or n.get("content", "")
                if content:
                    parts.append(str(content))
            elif n:
                parts.append(str(n))
        return sep.join(parts)

    async def send_group_forward(
        self, group_id: str | int, nodes: list[dict[str, Any]], *, _sender: str = ""
    ) -> Any:
        return await self._adapter.msg.send_group_forward_msg(
            group_id, nodes, _sender=_sender
        )

    async def send_private_forward(
        self, user_id: str | int, nodes: list[dict[str, Any]], *, _sender: str = ""
    ) -> Any:
        return await self._adapter.msg.send_private_forward_msg(
            user_id, nodes, _sender=_sender
        )

    async def reply_forward(
        self,
        ctx: MessageContext,
        nodes: list[Any],
        *,
        fallback_sep: str = "\n\n────────────\n\n",
    ) -> Any:
        """按上下文自动发送群/私聊合并转发，失败自动降级为纯文本回复。"""
        if not nodes:
            return None

        # 允许传入纯字符串列表，自动包装为标准节点
        normalized = [
            n if isinstance(n, dict) else self.make_node(str(n))
            for n in nodes
        ]
        sender = ctx._sender or ""

        try:
            if ctx.is_group and ctx.source_id:
                return await self.send_group_forward(ctx.source_id, normalized, _sender=sender)
            if ctx.is_private and (ctx.user_id or ctx.source_id):
                return await self.send_private_forward(
                    ctx.user_id or ctx.source_id, normalized, _sender=sender
                )
        except Exception:
            logger.exception("OneBot11 合并转发失败，自动降级为纯文本回复")

        plain = self.join_nodes(normalized, sep=fallback_sep)
        if plain:
            return await ctx.reply(plain)
        return None
