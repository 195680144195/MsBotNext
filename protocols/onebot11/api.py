"""OneBot11 API 封装 — 按功能分类的常用 API 方法（带 ID 参数校验）。"""

from __future__ import annotations

import logging
from typing import Any, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from protocols.onebot11.adapter import OneBot11Adapter


def _to_int_id(val: str | int, field_name: str) -> int:
    """将群号/QQ号/消息ID安全转为整数，非法输入抛出清晰 ValueError。"""
    if isinstance(val, bool):
        raise ValueError(f"无效的 {field_name}: {val!r}")
    if isinstance(val, int):
        return val
    s = str(val or "").strip()
    if not s or not (s.isdigit() or (s.startswith("-") and s[1:].isdigit())):
        raise ValueError(f"无效的 {field_name}: {val!r}")
    return int(s)


class MessageAPI:
    """消息相关 API。"""

    def __init__(self, adapter: OneBot11Adapter) -> None:
        self._a = adapter

    async def send_group_msg(
        self, group_id: str | int, message: str | list[dict], *, _sender: str = ""
    ) -> Any:
        """发送群消息。message 可以是 CQ 码字符串或消息段列表。"""
        gid = _to_int_id(group_id, "group_id")
        self._log_send(f"[群:{gid}]", message, _sender)
        return await self._a._send_action(
            "send_group_msg", {"group_id": gid, "message": message}
        )

    async def send_private_msg(
        self, user_id: str | int, message: str | list[dict],
        group_id: Optional[str | int] = None, *, _sender: str = ""
    ) -> Any:
        """发送私聊消息。group_id 可选，用于临时会话。"""
        uid = _to_int_id(user_id, "user_id")
        self._log_send(f"[私:{uid}]", message, _sender)
        params: dict[str, Any] = {"user_id": uid, "message": message}
        if group_id is not None:
            params["group_id"] = _to_int_id(group_id, "group_id")
        return await self._a._send_action("send_private_msg", params)

    def _log_send(self, target: str, message: str | list[dict], sender: str = "") -> None:
        """打印发送日志，使用发送者名作为 logger。"""
        display = self._format_for_log(message)
        log = logging.getLogger(sender) if sender else self._a.logger
        log.info("%s → %s", target, display)

    def _format_for_log(self, message: str | list[dict]) -> str:
        """格式化消息用于日志显示。"""
        if isinstance(message, str):
            from protocols.onebot11.formatter import clean_cq
            return clean_cq(message)
        parts = []
        for seg in message:
            if not isinstance(seg, dict):
                continue
            t = seg.get("type", "")
            d = seg.get("data", {})
            if not isinstance(d, dict):
                d = {}
            if t == "text":
                parts.append(str(d.get("text", "")))
            elif t == "at":
                qq = str(d.get("qq", "?"))
                parts.append("@全体成员" if qq.lower() == "all" else f"@{qq}")
            elif t == "image":
                parts.append("[图片]")
            elif t == "face":
                parts.append("[表情]")
            else:
                parts.append(f"[{t}]")
        return "".join(parts) or str(message)[:100]

    async def send_group_forward_msg(
        self, group_id: str | int, messages: list[dict], *, _sender: str = ""
    ) -> Any:
        """发送群合并转发消息。"""
        gid = _to_int_id(group_id, "group_id")
        self._log_send(f"[群:{gid}]", f"[合并转发:{len(messages)}条]", _sender)
        return await self._a._send_action(
            "send_group_forward_msg",
            {"group_id": gid, "messages": messages},
            timeout=60,
        )

    async def send_private_forward_msg(
        self, user_id: str | int, messages: list[dict], *, _sender: str = ""
    ) -> Any:
        """发送私聊合并转发消息。"""
        uid = _to_int_id(user_id, "user_id")
        self._log_send(f"[私:{uid}]", f"[合并转发:{len(messages)}条]", _sender)
        return await self._a._send_action(
            "send_private_forward_msg",
            {"user_id": uid, "messages": messages},
            timeout=60,
        )

    async def delete_msg(self, message_id: str | int) -> None:
        """撤回消息。"""
        mid = _to_int_id(message_id, "message_id")
        await self._a._send_action("delete_msg", {"message_id": mid})

    async def get_msg(self, message_id: str | int) -> Optional[dict[str, Any]]:
        """获取消息详情。"""
        try:
            mid = _to_int_id(message_id, "message_id")
            return await self._a._send_action("get_msg", {"message_id": mid})
        except Exception:
            return None

    async def get_forward_msg(self, id: str) -> Optional[dict[str, Any]]:
        """获取合并转发消息内容。"""
        try:
            return await self._a._send_action("get_forward_msg", {"id": id})
        except Exception:
            return None


class GroupAPI:
    """群相关 API。"""

    def __init__(self, adapter: OneBot11Adapter) -> None:
        self._a = adapter

    async def get_group_list(self) -> list[dict[str, Any]]:
        """获取群列表。"""
        result = await self._a._send_action("get_group_list")
        return result if isinstance(result, list) else []

    async def get_group_info(self, group_id: str | int) -> Optional[dict[str, Any]]:
        """获取群信息。"""
        try:
            gid = _to_int_id(group_id, "group_id")
            return await self._a._send_action("get_group_info", {"group_id": gid})
        except Exception:
            return None

    async def get_group_member_list(
        self, group_id: str | int
    ) -> list[dict[str, Any]]:
        """获取群成员列表。"""
        gid = _to_int_id(group_id, "group_id")
        result = await self._a._send_action("get_group_member_list", {"group_id": gid})
        return result if isinstance(result, list) else []

    async def get_group_member_info(
        self, group_id: str | int, user_id: str | int, no_cache: bool = False
    ) -> Optional[dict[str, Any]]:
        """获取群成员信息。"""
        try:
            gid = _to_int_id(group_id, "group_id")
            uid = _to_int_id(user_id, "user_id")
            return await self._a._send_action(
                "get_group_member_info",
                {"group_id": gid, "user_id": uid, "no_cache": no_cache},
            )
        except Exception:
            return None

    async def set_group_kick(
        self, group_id: str | int, user_id: str | int, reject_add_request: bool = False
    ) -> None:
        """踢出群成员。"""
        await self._a._send_action(
            "set_group_kick",
            {
                "group_id": _to_int_id(group_id, "group_id"),
                "user_id": _to_int_id(user_id, "user_id"),
                "reject_add_request": reject_add_request,
            },
        )

    async def set_group_ban(
        self, group_id: str | int, user_id: str | int, duration: int = 1800
    ) -> None:
        """群禁言。duration=0 解除禁言，默认 30 分钟。"""
        await self._a._send_action(
            "set_group_ban",
            {
                "group_id": _to_int_id(group_id, "group_id"),
                "user_id": _to_int_id(user_id, "user_id"),
                "duration": int(duration),
            },
        )

    async def set_group_whole_ban(
        self, group_id: str | int, enable: bool = True
    ) -> None:
        """全员禁言。"""
        await self._a._send_action(
            "set_group_whole_ban",
            {"group_id": _to_int_id(group_id, "group_id"), "enable": enable},
        )

    async def set_group_card(
        self, group_id: str | int, user_id: str | int, card: str = ""
    ) -> None:
        """设置群名片（备注）。card 为空则清除。"""
        await self._a._send_action(
            "set_group_card",
            {
                "group_id": _to_int_id(group_id, "group_id"),
                "user_id": _to_int_id(user_id, "user_id"),
                "card": card,
            },
        )

    async def set_group_name(
        self, group_id: str | int, group_name: str
    ) -> None:
        """设置群名称。"""
        await self._a._send_action(
            "set_group_name",
            {"group_id": _to_int_id(group_id, "group_id"), "group_name": group_name},
        )

    async def set_group_leave(
        self, group_id: str | int, is_dismiss: bool = False
    ) -> None:
        """退出群。is_dismiss=True 则解散（仅群主）。"""
        await self._a._send_action(
            "set_group_leave",
            {"group_id": _to_int_id(group_id, "group_id"), "is_dismiss": is_dismiss},
        )

    async def set_group_admin(
        self, group_id: str | int, user_id: str | int, enable: bool = True
    ) -> None:
        """设置/取消管理员。"""
        await self._a._send_action(
            "set_group_admin",
            {
                "group_id": _to_int_id(group_id, "group_id"),
                "user_id": _to_int_id(user_id, "user_id"),
                "enable": enable,
            },
        )

    async def set_group_special_title(
        self, group_id: str | int, user_id: str | int, special_title: str = ""
    ) -> None:
        """设置群头衔。"""
        await self._a._send_action(
            "set_group_special_title",
            {
                "group_id": _to_int_id(group_id, "group_id"),
                "user_id": _to_int_id(user_id, "user_id"),
                "special_title": special_title,
            },
        )


class FriendAPI:
    """好友相关 API。"""

    def __init__(self, adapter: OneBot11Adapter) -> None:
        self._a = adapter

    async def get_friend_list(self) -> list[dict[str, Any]]:
        """获取好友列表。"""
        result = await self._a._send_action("get_friend_list")
        return result if isinstance(result, list) else []

    async def get_stranger_info(
        self, user_id: str | int, no_cache: bool = False
    ) -> Optional[dict[str, Any]]:
        """获取陌生人信息。"""
        try:
            uid = _to_int_id(user_id, "user_id")
            return await self._a._send_action(
                "get_stranger_info",
                {"user_id": uid, "no_cache": no_cache},
            )
        except Exception:
            return None

    async def delete_friend(self, user_id: str | int) -> None:
        """删除好友。"""
        await self._a._send_action(
            "delete_friend", {"user_id": _to_int_id(user_id, "user_id")}
        )


class RequestAPI:
    """请求处理 API。"""

    def __init__(self, adapter: OneBot11Adapter) -> None:
        self._a = adapter

    async def set_friend_add_request(
        self, flag: str, approve: bool = True, remark: str = ""
    ) -> None:
        """处理好友请求。"""
        await self._a._send_action(
            "set_friend_add_request",
            {"flag": flag, "approve": approve, "remark": remark},
        )

    async def set_group_add_request(
        self, flag: str, sub_type: str, approve: bool = True, reason: str = ""
    ) -> None:
        """处理入群请求。sub_type: add / invite。"""
        await self._a._send_action(
            "set_group_add_request",
            {
                "flag": flag,
                "sub_type": sub_type,
                "approve": approve,
                "reason": reason,
            },
        )


class SystemAPI:
    """系统信息 API。"""

    def __init__(self, adapter: OneBot11Adapter) -> None:
        self._a = adapter

    async def get_login_info(self) -> Optional[dict[str, Any]]:
        """获取登录号信息（QQ号、昵称）。"""
        try:
            return await self._a._send_action("get_login_info")
        except Exception:
            return None

    async def get_status(self) -> Optional[dict[str, Any]]:
        """获取运行状态。"""
        try:
            return await self._a._send_action("get_status")
        except Exception:
            return None

    async def get_version_info(self) -> Optional[dict[str, Any]]:
        """获取 OneBot 实现版本信息。"""
        try:
            return await self._a._send_action("get_version_info")
        except Exception:
            return None

    async def get_cookies(self, domain: str = "") -> Optional[str]:
        """获取 Cookies（需要配置）。"""
        try:
            result = await self._a._send_action(
                "get_cookies", {"domain": domain}
            )
            return result.get("cookies", "") if isinstance(result, dict) else None
        except Exception:
            return None

    async def get_csrf_token(self) -> Optional[str]:
        """获取 CSRF Token。"""
        try:
            result = await self._a._send_action("get_csrf_token")
            return result.get("token", "") if isinstance(result, dict) else None
        except Exception:
            return None
