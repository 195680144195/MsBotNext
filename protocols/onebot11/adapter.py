"""OneBot11 WebSocket 协议适配器（扩展注册、自动缓存 self_id、Ping/Pong 僵死探测、容错解析）。"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from typing import Any, AsyncIterator, Optional

from core.context import MessageContext, SourceType
from core.protocol import ProtocolAdapter
from protocols.onebot11.api import (
    FriendAPI,
    GroupAPI,
    MessageAPI,
    RequestAPI,
    SystemAPI,
)
from protocols.onebot11.extensions import OneBot11ForwardExtension
from protocols.onebot11.formatter import clean_cq
from protocols.onebot11.models import (
    NoticeEvent,
    NoticeType,
    RequestEvent,
    RequestType,
    _opt_str,
    parse_segments,
)

_DEFAULT_WS_MAX_SIZE = 16 * 1024 * 1024  # 16 MiB，避免大群成员列表/合并转发触发 1009


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


class OneBot11Adapter(ProtocolAdapter):
    """OneBot11 WebSocket 协议适配器。"""

    PROTOCOL_NAME = "onebot11"
    _display_name = "OneBot11"

    def __init__(
        self,
        ws_url: str = "ws://127.0.0.1:3001",
        access_token: Optional[str] = None,
        api_timeout: float = 10.0,
        max_size: Optional[int] = _DEFAULT_WS_MAX_SIZE,
        ping_interval: Optional[float] = 30.0,
        ping_timeout: Optional[float] = 15.0,
    ) -> None:
        self._ws_url = ws_url
        self._access_token = access_token
        self._api_timeout = float(api_timeout)
        self._max_size = max_size
        self._ping_interval = ping_interval
        self._ping_timeout = ping_timeout

        self._ws: Any = None
        self._connected = False
        self._self_id = ""
        self._self_name = ""
        self._last_recv_time: float = 0.0
        self._login_info_task: Optional[asyncio.Task[Any]] = None
        self._seq = 0
        self._pending: dict[Any, asyncio.Future[Any]] = {}

        # API 分类实例
        self.msg = MessageAPI(self)
        self.group = GroupAPI(self)
        self.friend = FriendAPI(self)
        self.request = RequestAPI(self)
        self.system = SystemAPI(self)

        # 向框架注册 OneBot11 特有的合并转发扩展
        self.register_extension("forward", OneBot11ForwardExtension(self))

    # === ProtocolAdapter 属性 ===

    @property
    def display_name(self) -> str:
        return self._display_name

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def last_recv_time(self) -> float:
        return self._last_recv_time

    @property
    def supports_name_resolution(self) -> bool:
        return True

    def format_for_log(
        self, message: str, user_names: Optional[dict[str, str]] = None
    ) -> str:
        """将 CQ 码替换为简短标签，用于控制台显示。"""
        return clean_cq(message, user_names=user_names)

    # === 标准多平台角色查询 ===

    async def get_member_role(self, group_id: str, user_id: str) -> str:
        """实现框架标准 get_member_role 接口，返回 owner / admin / member。"""
        info = await self.group.get_group_member_info(group_id, user_id)
        if isinstance(info, dict):
            role = _opt_str(info.get("role")).lower()
            if role in ("owner", "admin", "member"):
                return role
        return "member"

    # === 连接管理 ===

    def _fail_all_pending(self, reason: str) -> None:
        pending = list(self._pending.values())
        self._pending.clear()
        for future in pending:
            if not future.done():
                future.set_exception(ConnectionError(reason))

    async def _fetch_login_info(self) -> None:
        """在 recv() 开始泵送响应后自动拉取并缓存 self_id 与 self_name。"""
        try:
            info = await self.system.get_login_info()
            if isinstance(info, dict):
                uid = _opt_str(info.get("user_id"))
                nick = _opt_str(info.get("nickname"))
                if uid:
                    self._self_id = uid
                if nick:
                    self._self_name = nick
                if uid or nick:
                    self.logger.info("已获取登录账号信息: %s (%s)", nick or "?", uid or "?")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            self.logger.debug("自动获取登录账号信息失败: %s", e)

    async def connect(self) -> None:
        """建立 WebSocket 连接（开启 Ping/Pong 僵死连接探测，兼容大包与不同 websockets 版本）。"""
        try:
            import websockets
        except ImportError:
            raise RuntimeError(
                "需要安装 websockets 库: pip install websockets"
            ) from None

        headers: dict[str, str] = {}
        if self._access_token:
            headers["Authorization"] = f"Bearer {self._access_token}"

        connect_kwargs: dict[str, Any] = {
            "max_size": self._max_size,
            "ping_interval": self._ping_interval,
            "ping_timeout": self._ping_timeout,
        }
        if headers:
            try:
                sig = inspect.signature(websockets.connect)
                if "additional_headers" in sig.parameters:
                    connect_kwargs["additional_headers"] = headers
                elif "extra_headers" in sig.parameters:
                    connect_kwargs["extra_headers"] = headers
            except Exception:
                connect_kwargs["additional_headers"] = headers

        self.logger.info("正在连接 %s ...", self._ws_url)
        self._ws = await websockets.connect(self._ws_url, **connect_kwargs)
        self._connected = True
        self._last_recv_time = time.monotonic()
        self.logger.info("已连接")

    async def disconnect(self) -> None:
        """断开 WebSocket 连接（确保异常时也能彻底清理 _ws、登录信息任务与 _pending）。"""
        self._connected = False
        if self._login_info_task is not None and not self._login_info_task.done():
            self._login_info_task.cancel()
            try:
                await self._login_info_task
            except asyncio.CancelledError:
                pass
        self._login_info_task = None

        ws = self._ws
        self._ws = None
        try:
            if ws is not None:
                await ws.close()
        finally:
            self._fail_all_pending("Connection closed")
            self.logger.info("已断开")

    # === 消息接收 ===

    async def recv(self) -> AsyncIterator[MessageContext]:
        """接收并转换 OneBot11 事件为 MessageContext。"""
        if not self._ws:
            raise RuntimeError("未连接到 OneBot11")

        # recv 开始读取帧时并行拉取一次 login_info 缓存 self_id / self_name
        if not self._self_id or not self._self_name:
            self._login_info_task = asyncio.create_task(
                self._fetch_login_info(), name="onebot11_login_info"
            )

        cancelled = False
        try:
            async for raw_message in self._ws:
                if not self._connected:
                    break
                self._last_recv_time = time.monotonic()

                try:
                    data = json.loads(raw_message)
                except (json.JSONDecodeError, TypeError):
                    self.logger.warning("收到无效 JSON: %s", str(raw_message)[:200])
                    continue

                if not isinstance(data, dict):
                    self.logger.warning("收到非对象 JSON 数据，已忽略: %s", str(data)[:200])
                    continue

                # 从任意带 self_id 的首包事件（含 lifecycle/heartbeat）即时缓存 self_id
                if not self._self_id and data.get("self_id") is not None:
                    self._self_id = _opt_str(data.get("self_id"))

                # API 响应（有 echo 字段）
                echo = data.get("echo")
                if echo is not None:
                    self._handle_api_response(echo, data)
                    continue

                post_type = _opt_str(data.get("post_type"))

                if post_type == "meta_event":
                    self._handle_meta_event(data)
                    continue

                try:
                    ctx = self._to_context(data, post_type)
                except Exception:
                    self.logger.exception("解析 OneBot11 事件失败，已跳过")
                    continue

                if ctx is not None:
                    yield ctx

        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception:
            self.logger.exception("消息接收异常")
        finally:
            if self._login_info_task is not None and not self._login_info_task.done():
                self._login_info_task.cancel()
            if not cancelled:
                self._connected = False
                self._fail_all_pending("WebSocket connection closed")

    # === 事件转换 ===

    def _to_context(
        self, data: dict[str, Any], post_type: str
    ) -> Optional[MessageContext]:
        if post_type == "message":
            return self._message_to_context(data)
        if post_type == "notice":
            return self._notice_to_context(data)
        if post_type == "request":
            return self._request_to_context(data)
        self.logger.debug("忽略未知 post_type: %s", post_type)
        return None

    def _message_to_context(self, data: dict[str, Any]) -> MessageContext:
        message_type = _opt_str(data.get("message_type"))

        if message_type == "group":
            source_type = SourceType.GROUP
            source_id = _opt_str(data.get("group_id"))
        elif message_type == "private":
            source_type = SourceType.PRIVATE
            source_id = _opt_str(data.get("user_id"))
        else:
            source_type = SourceType.UNKNOWN
            source_id = ""

        sender = data.get("sender")
        if not isinstance(sender, dict):
            sender = {}

        raw_message = _opt_str(data.get("raw_message"))
        message_payload = data.get("message")
        if not raw_message and isinstance(message_payload, str):
            raw_message = message_payload

        user_name = _opt_str(sender.get("nickname")) or _opt_str(sender.get("card"))

        return MessageContext(
            source_type=source_type,
            source_id=source_id,
            user_id=_opt_str(data.get("user_id")),
            user_name=user_name,
            message_id=_opt_str(data.get("message_id")),
            raw_message=raw_message,
            content={
                "message": message_payload if message_payload is not None else [],
                "segments": parse_segments(message_payload),
                "message_type": message_type,
                "sub_type": _opt_str(data.get("sub_type")),
                "self_id": _opt_str(data.get("self_id")) or self._self_id,
                "sender": sender,
                "original": data,
            },
            timestamp=_safe_float(data.get("time"), 0.0),
            protocol_name="onebot11",
            post_type="message",
        )

    def _notice_to_context(self, data: dict[str, Any]) -> Optional[MessageContext]:
        event = NoticeEvent.from_raw(data)

        if event.notice_type == NoticeType.UNKNOWN:
            self.logger.debug("忽略未知通知事件: %s", data)
            return None

        raw_message = self._format_notice(event)

        if event.group_id:
            source_type = SourceType.GROUP
            source_id = event.group_id
        elif event.user_id:
            source_type = SourceType.PRIVATE
            source_id = event.user_id
        else:
            source_type = SourceType.UNKNOWN
            source_id = ""

        return MessageContext(
            source_type=source_type,
            source_id=source_id,
            user_id=event.user_id,
            raw_message=raw_message,
            content={
                "notice_type": event.notice_type.value,
                "notice_event": event,
                "self_id": _opt_str(data.get("self_id")) or self._self_id,
                "original": data,
            },
            timestamp=_safe_float(data.get("time"), 0.0),
            protocol_name="onebot11",
            post_type="notice",
        )

    def _format_notice(self, event: NoticeEvent) -> str:
        t = event.notice_type

        if t == NoticeType.GROUP_INCREASE:
            who = event.user_id
            how = "被邀请加入" if event.sub_type == "invite" else "加入"
            return f"[通知] {who} {how}了群聊"

        if t == NoticeType.GROUP_DECREASE:
            who = event.user_id
            if event.sub_type == "leave":
                return f"[通知] {who} 退出了群聊"
            if event.sub_type == "kick":
                return f"[通知] {who} 被 {event.operator_id} 踢出了群聊"
            if event.sub_type == "kick_me":
                return f"[通知] {who} 被踢出（自己）"
            return f"[通知] {who} 离开了群聊 (sub_type={event.sub_type})"

        if t == NoticeType.GROUP_RECALL:
            return f"[通知] {event.operator_id} 撤回了 {event.user_id} 的消息"

        if t == NoticeType.FRIEND_RECALL:
            return "[通知] 好友撤回了一条消息"

        if t == NoticeType.GROUP_ADMIN:
            action = "成为" if event.sub_type == "set" else "被取消"
            return f"[通知] {event.user_id} {action}管理员"

        if t == NoticeType.GROUP_BAN:
            if event.duration == 0:
                return f"[通知] {event.operator_id} 解除了 {event.user_id} 的禁言"
            mins = event.duration // 60
            return f"[通知] {event.operator_id} 禁言了 {event.user_id} ({mins}分钟)"

        if t == NoticeType.GROUP_CARD:
            return f"[通知] {event.user_id} 修改了群名片"

        if t == NoticeType.GROUP_UPLOAD:
            return f"[通知] {event.user_id} 上传了文件: {event.file_name}"

        if t == NoticeType.FRIEND_ADD:
            return f"[通知] 新好友: {event.user_id}"

        if t == NoticeType.NOTIFY:
            sub = event.sub_type
            if sub == "poke":
                if event.group_id:
                    return f"[戳一戳] {event.user_id} 戳了 {event.target_id}"
                return f"[戳一戳] {event.user_id} 戳了你"
            if sub == "lucky_king":
                return f"[红包运气王] {event.target_id} 是运气王"
            if sub == "honor":
                return f"[群荣誉] {event.user_id} 获得了群荣誉"
            if sub == "title":
                return f"[头衔变更] {event.user_id} 获得了新头衔"
            return f"[通知] {sub}: {event.user_id}"

        if t == NoticeType.GROUP_MSG_EMOJI_LIKE:
            return f"[表情回应] {event.user_id} 对消息 {event.message_id} 表示了回应"

        return f"[通知] {t.value}: user={event.user_id}"

    def _request_to_context(self, data: dict[str, Any]) -> MessageContext:
        event = RequestEvent.from_raw(data)

        raw_message = self._format_request(event)

        return MessageContext(
            source_type=SourceType.GROUP if event.group_id else SourceType.PRIVATE,
            source_id=event.group_id or event.user_id,
            user_id=event.user_id,
            raw_message=raw_message,
            content={
                "request_type": event.request_type.value,
                "request_event": event,
                "self_id": _opt_str(data.get("self_id")) or self._self_id,
                "original": data,
            },
            timestamp=_safe_float(data.get("time"), 0.0),
            protocol_name="onebot11",
            post_type="request",
        )

    def _format_request(self, event: RequestEvent) -> str:
        if event.request_type == RequestType.FRIEND:
            return f"[请求] 好友请求: {event.user_id} ({event.comment})"
        if event.request_type == RequestType.GROUP:
            action = "加入" if event.sub_type == "add" else "邀请入"
            return (
                f"[请求] {event.user_id} 请求{action}群 {event.group_id}"
                f" ({event.comment})"
            )
        return f"[请求] {event.request_type.value}: {event.user_id}"

    # === API 响应 & 元事件 ===

    def _handle_api_response(self, echo: Any, data: dict[str, Any]) -> None:
        try:
            echo_key: Any = int(echo)
        except (ValueError, TypeError):
            echo_key = echo
        future = self._pending.pop(echo_key, None)
        if future and not future.done():
            retcode = data.get("retcode")
            status = _opt_str(data.get("status")).lower()
            if retcode == 0 or (status == "async" and retcode in (0, 1)):
                future.set_result(data.get("data"))
            else:
                future.set_exception(
                    RuntimeError(
                        f"OneBot11 API error: retcode={retcode}, "
                        f"msg={data.get('msg')}, wording={data.get('wording')}"
                    )
                )

    def _handle_meta_event(self, data: dict[str, Any]) -> None:
        meta_type = _opt_str(data.get("meta_event_type"))
        if meta_type == "heartbeat":
            self.logger.debug("心跳")
        elif meta_type == "lifecycle":
            self.logger.info("生命周期事件: %s", data.get("sub_type"))

    # === 底层发送 ===

    async def _send_action(
        self,
        action: str,
        params: Optional[dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Any:
        if not self._ws or not self._connected:
            raise ConnectionError("未连接到 OneBot11")

        self._seq += 1
        echo = self._seq

        payload = {"action": action, "params": params or {}, "echo": echo}
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[echo] = future

        try:
            await self._ws.send(json.dumps(payload))
            return await asyncio.wait_for(future, timeout=timeout or self._api_timeout)
        except asyncio.TimeoutError:
            raise TimeoutError(
                f"OneBot11 API timeout: {action} (echo={echo})"
            ) from None
        finally:
            self._pending.pop(echo, None)

    # === 便捷方法（保持与现有插件完全兼容）===

    async def send_group_message(
        self, group_id: str, message: str, **kwargs: Any
    ) -> Any:
        sender = kwargs.pop("_sender", "")
        return await self.msg.send_group_msg(group_id, message, _sender=sender)

    async def send_private_message(
        self, user_id: str, message: str, **kwargs: Any
    ) -> Any:
        sender = kwargs.pop("_sender", "")
        return await self.msg.send_private_msg(user_id, message, _sender=sender)

    async def send_group_forward(
        self, group_id: str, nodes: list[Any], **kwargs: Any
    ) -> Any:
        sender = kwargs.pop("_sender", "")
        return await self.msg.send_group_forward_msg(group_id, nodes, _sender=sender)

    async def send_private_forward(
        self, user_id: str, nodes: list[Any], **kwargs: Any
    ) -> Any:
        sender = kwargs.pop("_sender", "")
        return await self.msg.send_private_forward_msg(user_id, nodes, _sender=sender)

    async def call_api(
        self, action: str, params: Optional[dict[str, Any]] = None, **kwargs: Any
    ) -> Any:
        return await self._send_action(action, params)

    async def get_group_list(self) -> list[dict[str, Any]]:
        return await self.group.get_group_list()

    async def get_group_info(self, group_id: str) -> Optional[dict[str, Any]]:
        return await self.group.get_group_info(group_id)

    async def get_group_name(self, group_id: str) -> Optional[str]:
        info = await self.group.get_group_info(group_id)
        if isinstance(info, dict):
            return info.get("group_name")
        return None

    async def get_user_info(self, user_id: str) -> Optional[dict[str, Any]]:
        return await self.friend.get_stranger_info(user_id)

    async def get_user_name(self, user_id: str) -> Optional[str]:
        info = await self.friend.get_stranger_info(user_id)
        if isinstance(info, dict):
            return info.get("nickname")
        return None

    async def get_friend_list(self) -> list[dict[str, Any]]:
        return await self.friend.get_friend_list()
