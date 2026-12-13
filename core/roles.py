"""标准身份角色接口 — 仅提供超级管理员、群主、群管理员、群成员的统一多平台查询。"""

from __future__ import annotations

import logging
import time
from enum import Enum
from typing import TYPE_CHECKING, Any, Callable, Optional

from core.context import MessageContext

if TYPE_CHECKING:
    from core.config import BotConfig
    from core.protocol import ProtocolAdapter

logger = logging.getLogger("msbot.roles")

_ROLE_CACHE_TTL = 60.0
_ROLE_CACHE_MAX = 2000


class UserRole(str, Enum):
    """标准用户身份角色。"""

    SUPER_ADMIN = "super_admin"  # 机器人超级管理员
    GROUP_OWNER = "owner"        # 群主
    GROUP_ADMIN = "admin"        # 群管理员
    GROUP_MEMBER = "member"      # 群成员 / 普通用户


def normalize_group_role(raw_role: Any) -> UserRole:
    """将各协议返回的群角色字符串统一归一化为 UserRole。"""
    s = str(raw_role or "").strip().lower()
    if s in ("owner", "creator", "group_owner", "群主"):
        return UserRole.GROUP_OWNER
    if s in ("admin", "administrator", "group_admin", "moderator", "管理员"):
        return UserRole.GROUP_ADMIN
    return UserRole.GROUP_MEMBER


class RoleChecker:
    """多平台统一身份角色查询器（支持消息上下文优先 + 协议接口兜底与短期缓存）。"""

    def __init__(
        self,
        config: BotConfig,
        protocol_getter: Optional[Callable[[], Optional[ProtocolAdapter]]] = None,
    ) -> None:
        self._config = config
        self._protocol_getter = protocol_getter
        # (group_id, user_id) -> (UserRole, expire_monotonic)
        self._cache: dict[tuple[str, str], tuple[UserRole, float]] = {}

    def _get_protocol(self, ctx: Optional[MessageContext] = None) -> Optional[ProtocolAdapter]:
        if ctx is not None and ctx._protocol is not None:
            return ctx._protocol
        if self._protocol_getter is not None:
            return self._protocol_getter()
        return None

    def invalidate_cache(
        self, group_id: Optional[str] = None, user_id: Optional[str] = None
    ) -> None:
        """清除角色缓存（支持按群、按用户或全部清除）。"""
        if group_id is None and user_id is None:
            self._cache.clear()
            return
        gid = str(group_id) if group_id is not None else None
        uid = str(user_id) if user_id is not None else None
        for key in list(self._cache.keys()):
            if (gid is None or key[0] == gid) and (uid is None or key[1] == uid):
                self._cache.pop(key, None)

    def _put_cache(self, group_id: str, user_id: str, role: UserRole) -> None:
        if len(self._cache) >= _ROLE_CACHE_MAX:
            self._cache.pop(next(iter(self._cache)))
        self._cache[(group_id, user_id)] = (role, time.monotonic() + _ROLE_CACHE_TTL)

    # === 标准查询接口 ===

    def is_super_admin(self, user_id: str) -> bool:
        """判断用户是否为机器人超级管理员。"""
        if not user_id:
            return False
        return self._config.is_super_admin(str(user_id))

    async def get_group_role(self, ctx: MessageContext) -> UserRole:
        """获取用户在当前群中的角色（群主 / 群管理员 / 群成员）；非群聊返回 GROUP_MEMBER。"""
        if not ctx.is_group or not ctx.source_id or not ctx.user_id:
            return UserRole.GROUP_MEMBER

        # 1. 优先读取事件自带的 sender.role（零额外网络请求）
        sender = ctx.content.get("sender")
        if isinstance(sender, dict) and sender.get("role"):
            role = normalize_group_role(sender["role"])
            self._put_cache(ctx.source_id, ctx.user_id, role)
            return role

        # 2. 查询短期缓存
        cache_key = (ctx.source_id, ctx.user_id)
        cached = self._cache.get(cache_key)
        if cached is not None and time.monotonic() < cached[1]:
            return cached[0]

        # 3. 通过协议标准接口 get_member_role() 查询
        proto = self._get_protocol(ctx)
        if proto is not None:
            try:
                raw_role = await proto.get_member_role(ctx.source_id, ctx.user_id)
                role = normalize_group_role(raw_role)
                self._put_cache(ctx.source_id, ctx.user_id, role)
                return role
            except NotImplementedError:
                pass
            except Exception as e:
                logger.debug("查询群成员角色失败 (群:%s, 用户:%s): %s", ctx.source_id, ctx.user_id, e)

        return UserRole.GROUP_MEMBER

    async def get_role(self, ctx: MessageContext) -> UserRole:
        """获取用户最高标准身份：SUPER_ADMIN > GROUP_OWNER > GROUP_ADMIN > GROUP_MEMBER。"""
        if self.is_super_admin(ctx.user_id):
            return UserRole.SUPER_ADMIN
        if ctx.is_group:
            return await self.get_group_role(ctx)
        return UserRole.GROUP_MEMBER

    async def is_group_owner(
        self, ctx: MessageContext, *, include_super_admin: bool = False
    ) -> bool:
        """判断是否为群主（可选包含超级管理员）。"""
        if include_super_admin and self.is_super_admin(ctx.user_id):
            return True
        if not ctx.is_group:
            return False
        return (await self.get_group_role(ctx)) == UserRole.GROUP_OWNER

    async def is_group_admin(
        self, ctx: MessageContext, *, include_super_admin: bool = True
    ) -> bool:
        """判断是否为群管理员或群主（默认同时放行超级管理员）。"""
        if include_super_admin and self.is_super_admin(ctx.user_id):
            return True
        if not ctx.is_group:
            return False
        role = await self.get_group_role(ctx)
        return role in (UserRole.GROUP_OWNER, UserRole.GROUP_ADMIN)

    async def is_group_member(self, ctx: MessageContext) -> bool:
        """判断是否为有效群成员。"""
        return bool(ctx.is_group and ctx.source_id and ctx.user_id)

    async def has_role(self, ctx: MessageContext, required: str | UserRole) -> bool:
        """通用角色门槛判断（支持 super_admin / owner / admin / member）。"""
        target = required.value if isinstance(required, UserRole) else str(required).strip().lower()
        if target in ("super_admin", "superadmin"):
            return self.is_super_admin(ctx.user_id)
        if target in ("owner", "group_owner"):
            return await self.is_group_owner(ctx, include_super_admin=True)
        if target in ("admin", "group_admin"):
            return await self.is_group_admin(ctx, include_super_admin=True)
        if target in ("member", "group_member"):
            return await self.is_group_member(ctx) or self.is_super_admin(ctx.user_id)
        return True
