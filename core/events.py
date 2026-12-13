"""事件总线 — 异步发布-订阅事件系统。"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Coroutine

logger = logging.getLogger("msbot.events")

EventHandler = Callable[..., Coroutine[Any, Any, None]]


def _handler_name(handler: Any) -> str:
    return (
        getattr(handler, "__qualname__", None)
        or getattr(handler, "__name__", None)
        or repr(handler)
    )


@dataclass
class EventBus:
    """异步事件总线。

    预定义事件：message / notice / request / lifecycle / error
    也支持任意自定义事件。
    """

    _handlers: dict[str, list[EventHandler]] = field(
        default_factory=lambda: {
            "message": [],
            "notice": [],
            "request": [],
            "lifecycle": [],
            "error": [],
        }
    )

    def on(self, event_type: str) -> Callable[[EventHandler], EventHandler]:
        """装饰器注册。"""

        def decorator(func: EventHandler) -> EventHandler:
            self.subscribe(event_type, func)
            return func

        return decorator

    def subscribe(self, event_type: str, handler: EventHandler) -> None:
        """程序化注册。重复注册会被忽略。"""
        if event_type not in self._handlers:
            self._handlers[event_type] = []
        if handler not in self._handlers[event_type]:
            self._handlers[event_type].append(handler)

    def unsubscribe(self, event_type: str, handler: EventHandler) -> None:
        """移除处理器（使用值相等 !=，正确支持绑定方法 self.method 退订）。"""
        if event_type in self._handlers:
            self._handlers[event_type] = [
                h for h in self._handlers[event_type] if h != handler
            ]

    async def emit(self, event_type: str, *args: Any, **kwargs: Any) -> None:
        """触发事件。单个 handler 异常不中断其他 handler。"""
        # 迭代副本，防止 handler 内部调用 subscribe/unsubscribe 导致竞态
        for handler in list(self._handlers.get(event_type, [])):
            try:
                await handler(*args, **kwargs)
            except Exception:
                logger.exception(
                    "Event handler error: event=%s, handler=%s",
                    event_type,
                    _handler_name(handler),
                )

    def handler_count(self, event_type: str) -> int:
        return len(self._handlers.get(event_type, []))
