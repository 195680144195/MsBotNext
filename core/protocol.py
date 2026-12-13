"""协议适配器抽象 — 多平台通用接口 + 协议特有扩展注册机制。"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from typing import Any, AsyncIterator, Optional

from core.context import MessageContext


class ProtocolAdapter(ABC):
    """多平台协议适配器抽象基类。

    通用接口（所有平台统一）：
    - 基础属性：name / display_name / connected / self_id / self_name
    - 生命周期：connect() / disconnect() / recv()
    - 基础消息：send_group_message() / send_private_message()
    - 角色查询：get_member_role(group_id, user_id) -> "owner"|"admin"|"member"
    - 扩展注册：register_extension() / get_extension() / has_extension()
      平台特有能力（如 OneBot11 合并转发、官方 Bot 富媒体卡片/按钮等）由各协议层
      自行定义并注册进框架，不污染通用基类。
    """

    PROTOCOL_NAME: str = ""  # 子类必须覆盖，如 "onebot11" / "qq_official"

    def _ensure_extensions(self) -> dict[str, Any]:
        ext = self.__dict__.get("_extensions")
        if ext is None:
            ext = {}
            self._extensions = ext
        return ext

    # === 扩展能力注册（协议特有接口）===

    def register_extension(self, name: str, extension: Any) -> None:
        """注册协议特有扩展能力（例如 OneBot11 注册 'forward'）。"""
        key = str(name).strip().lower()
        if not key:
            raise ValueError("扩展名不能为空")
        self._ensure_extensions()[key] = extension
        self.logger.debug("已注册协议扩展: %s.%s", self.name, key)

    def get_extension(self, name: str) -> Optional[Any]:
        """获取已注册的协议扩展对象；不支持时返回 None。"""
        return self._ensure_extensions().get(str(name).strip().lower())

    def has_extension(self, name: str) -> bool:
        """检查当前协议是否支持指定扩展能力。"""
        return str(name).strip().lower() in self._ensure_extensions()

    @property
    def extensions(self) -> dict[str, Any]:
        """返回当前协议已注册的全部扩展（只读浅拷贝）。"""
        return dict(self._ensure_extensions())

    # === 通用属性 ===

    @property
    def name(self) -> str:
        return self.PROTOCOL_NAME

    @property
    def display_name(self) -> str:
        return self.name

    @property
    def logger(self) -> logging.Logger:
        return logging.getLogger(self.display_name)

    @property
    def self_id(self) -> str:
        """机器人自身平台 ID（连接成功后由协议层自动填充）。"""
        return str(self.__dict__.get("_self_id", "") or "")

    @property
    def self_name(self) -> str:
        """机器人自身昵称（连接成功后由协议层自动填充）。"""
        return str(self.__dict__.get("_self_name", "") or "")

    @property
    def supports_name_resolution(self) -> bool:
        """是否支持群名/用户名解析。声明后框架主动缓存。"""
        return False

    @property
    @abstractmethod
    def connected(self) -> bool:
        ...

    # === 必须实现的通用生命周期与发消息接口 ===

    @abstractmethod
    async def connect(self) -> None:
        ...

    @abstractmethod
    async def disconnect(self) -> None:
        ...

    @abstractmethod
    async def recv(self) -> AsyncIterator[MessageContext]:
        ...

    @abstractmethod
    async def send_group_message(self, group_id: str, message: str, **kwargs: Any) -> Any:
        ...

    @abstractmethod
    async def send_private_message(self, user_id: str, message: str, **kwargs: Any) -> Any:
        ...

    # === 可选通用接口 ===

    async def get_member_role(self, group_id: str, user_id: str) -> str:
        """查询用户在群中的标准角色，返回 'owner' / 'admin' / 'member'。"""
        raise NotImplementedError(f"{self.display_name} 未实现 get_member_role")

    async def call_api(
        self, action: str, params: Optional[dict[str, Any]] = None, **kwargs: Any
    ) -> Any:
        """逃生舱口：调用协议原生 API。核心框架不依赖此方法。"""
        raise NotImplementedError(f"{self.display_name} 不支持 call_api")

    async def get_group_info(self, group_id: str) -> Optional[dict[str, Any]]:
        """获取群信息（被核心框架的群名缓存使用）。"""
        raise NotImplementedError

    async def get_group_name(self, group_id: str) -> Optional[str]:
        """获取群名称。协议实现此方法后框架自动缓存。"""
        raise NotImplementedError

    async def get_user_name(self, user_id: str) -> Optional[str]:
        """获取用户昵称。协议实现此方法后框架自动缓存。"""
        raise NotImplementedError

    def format_for_log(
        self, message: str, user_names: Optional[dict[str, str]] = None
    ) -> str:
        """控制台消息格式化。不影响原始数据。"""
        return message
