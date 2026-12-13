"""群过滤 — 白名单/黑名单消息过滤器。"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from core.context import MessageContext, SourceType
from core.router import MessageHandler

if TYPE_CHECKING:
    from core.config import BotConfig

logger = logging.getLogger("msbot.filter")


class GroupFilter(MessageHandler):
    """群白名单/黑名单过滤器。

    在路由链最前面执行：
    - mode=0: 全部放行
    - mode=1: 白名单，只放行列表中的群
    - mode=2: 黑名单，丢弃列表中的群
    - 私聊/其他类型永远放行

    配置 log_filtered=1 可打印被丢弃的消息（调试用）。
    """

    def __init__(self, config: BotConfig) -> None:
        self._config = config

    async def handle(self, ctx: MessageContext) -> bool:
        if ctx.source_type != SourceType.GROUP:
            return False

        if self._config.group_filter_mode == 0:
            return False

        if self._config.should_listen(ctx.source_id):
            return False

        # 消息被过滤
        if self._config.log_filtered:
            logger.info(
                "已过滤: [群:%s] %s: %s",
                ctx.source_id,
                ctx.user_name or ctx.user_id,
                ctx.raw_message[:50],
            )
        return True
