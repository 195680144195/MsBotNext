"""消息路由器 — 处理器链模式的消息分发。"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from typing import Optional

from core.context import MessageContext

logger = logging.getLogger("msbot.router")


class MessageHandler(ABC):
    """消息处理器接口。"""

    @abstractmethod
    async def handle(self, ctx: MessageContext) -> bool:
        """返回 True 消费消息（停止传播），False 传递给下一个。"""
        ...


class Router:
    """消息路由器。维护有序处理器链，first-true-win，异常不中断。"""

    def __init__(self) -> None:
        self._handlers: list[MessageHandler] = []

    def add_handler(self, handler: MessageHandler, index: Optional[int] = None) -> None:
        if handler in self._handlers:
            return
        if index is not None:
            self._handlers.insert(index, handler)
        else:
            self._handlers.append(handler)

    def remove_handler(self, handler: MessageHandler) -> None:
        self._handlers = [h for h in self._handlers if h is not handler]

    def clear(self) -> None:
        """清空所有处理器。"""
        self._handlers.clear()

    @property
    def handlers(self) -> list[MessageHandler]:
        return list(self._handlers)

    async def process(self, ctx: MessageContext) -> bool:
        """将消息传递给处理器链。返回 True 表示被消费。"""
        # 迭代快照，防止动态 /load /reload /unload 并发修改处理器链
        for handler in list(self._handlers):
            try:
                if await handler.handle(ctx):
                    return True
            except Exception:
                name = getattr(handler, "__qualname__", None) or handler.__class__.__qualname__
                logger.exception("Handler error: %s", name)
        return False
