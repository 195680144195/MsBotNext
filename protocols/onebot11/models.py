"""OneBot11 数据模型 — 消息段、事件结构（防 null 变 'None'、兼容字符串格式消息）。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

_CQ_SEG_RE = re.compile(r"\[CQ:([a-zA-Z0-9_.-]+)(?:,([^\]]*))?\]")


def _opt_str(val: Any) -> str:
    """将可选值安全转为字符串：None 返回空串，绝不返回 'None'。"""
    if val is None:
        return ""
    return str(val)


def _opt_int(val: Any, default: int = 0) -> int:
    if val is None:
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _unescape_cq(s: str) -> str:
    return (
        s.replace("&#44;", ",")
        .replace("&#91;", "[")
        .replace("&#93;", "]")
        .replace("&amp;", "&")
    )


# ---------------------------------------------------------------------------
# 消息段
# ---------------------------------------------------------------------------


@dataclass
class MessageSegment:
    """OneBot11 消息段。"""

    type: str
    data: dict[str, Any] = field(default_factory=dict)

    @property
    def is_text(self) -> bool:
        return self.type == "text"

    @property
    def is_at(self) -> bool:
        return self.type == "at"

    @property
    def is_image(self) -> bool:
        return self.type == "image"

    @property
    def is_reply(self) -> bool:
        return self.type == "reply"

    @property
    def text(self) -> str:
        """获取文本内容（仅 text 类型有效）。"""
        return _opt_str(self.data.get("text"))

    @property
    def qq(self) -> str:
        """获取 @ 的 QQ 号（仅 at 类型有效）。"""
        return _opt_str(self.data.get("qq"))

    @property
    def url(self) -> str:
        """获取图片/文件 URL。"""
        return _opt_str(self.data.get("url"))

    @property
    def file_id(self) -> str:
        """获取文件 ID。"""
        return _opt_str(self.data.get("file")) or _opt_str(self.data.get("id"))

    @classmethod
    def text_seg(cls, text: str) -> MessageSegment:
        return cls(type="text", data={"text": text})

    @classmethod
    def at_seg(cls, qq: str) -> MessageSegment:
        return cls(type="at", data={"qq": qq})

    @classmethod
    def image_seg(cls, file: str, **kwargs: Any) -> MessageSegment:
        return cls(type="image", data={"file": file, **kwargs})

    @classmethod
    def face_seg(cls, face_id: int | str) -> MessageSegment:
        return cls(type="face", data={"id": str(face_id)})

    @classmethod
    def reply_seg(cls, message_id: int | str) -> MessageSegment:
        return cls(type="reply", data={"id": str(message_id)})


def parse_segments(message: Any) -> list[MessageSegment]:
    """将 OneBot11 消息（支持数组格式与 CQ 码字符串格式）解析为 MessageSegment 列表。"""
    if isinstance(message, list):
        segments: list[MessageSegment] = []
        for seg in message:
            if not isinstance(seg, dict):
                continue
            seg_data = seg.get("data")
            segments.append(
                MessageSegment(
                    type=_opt_str(seg.get("type")),
                    data=seg_data if isinstance(seg_data, dict) else {},
                )
            )
        return segments

    if isinstance(message, str):
        if not message:
            return []
        segments = []
        pos = 0
        for m in _CQ_SEG_RE.finditer(message):
            if m.start() > pos:
                plain = _unescape_cq(message[pos:m.start()])
                if plain:
                    segments.append(MessageSegment.text_seg(plain))
            cq_type = m.group(1)
            raw_params = m.group(2) or ""
            params: dict[str, Any] = {}
            if raw_params:
                for pair in raw_params.split(","):
                    if "=" in pair:
                        k, v = pair.split("=", 1)
                        params[k.strip()] = _unescape_cq(v)
            segments.append(MessageSegment(type=cq_type, data=params))
            pos = m.end()
        if pos < len(message):
            tail = _unescape_cq(message[pos:])
            if tail:
                segments.append(MessageSegment.text_seg(tail))
        return segments

    return []


# ---------------------------------------------------------------------------
# 通知事件类型
# ---------------------------------------------------------------------------


class NoticeType(Enum):
    """OneBot11 通知事件类型。"""

    # 群消息
    GROUP_RECALL = "group_recall"            # 群消息撤回
    GROUP_UPLOAD = "group_upload"            # 群文件上传
    GROUP_ADMIN = "group_admin"              # 群管理员变动
    GROUP_DECREASE = "group_decrease"        # 群成员减少
    GROUP_INCREASE = "group_increase"        # 群成员增加
    GROUP_BAN = "group_ban"                  # 群禁言
    GROUP_CARD = "group_card"                # 群名片修改
    GROUP_MSG_EMOJI_LIKE = "group_msg_emoji_like"  # 表情回应

    # 好友
    FRIEND_ADD = "friend_add"                # 好友添加
    FRIEND_RECALL = "friend_recall"          # 好友消息撤回
    OFFLINE_FILE = "offline_file"            # 离线文件上传

    # 通知
    NOTIFY = "notify"                        # 系统通知（戳一戳等）

    UNKNOWN = "unknown"


@dataclass
class NoticeEvent:
    """通知事件结构化数据。"""

    notice_type: NoticeType
    raw: dict[str, Any]

    # 通用字段
    group_id: str = ""
    user_id: str = ""
    operator_id: str = ""

    # 群成员变动
    sub_type: str = ""       # approve / invite / leave / kick / kick_me

    # 撤回
    message_id: str = ""

    # 禁言
    duration: int = 0        # 禁言时长（秒），0=解除

    # 群文件
    file_name: str = ""
    file_size: int = 0

    # 系统通知（戳一戳等）
    target_id: str = ""

    @classmethod
    def from_raw(cls, data: dict[str, Any]) -> NoticeEvent:
        """从原始 OneBot11 事件安全构造。"""
        notice_type_str = _opt_str(data.get("notice_type"))
        try:
            notice_type = NoticeType(notice_type_str)
        except ValueError:
            notice_type = NoticeType.UNKNOWN

        event = cls(
            notice_type=notice_type,
            raw=data,
            group_id=_opt_str(data.get("group_id")),
            user_id=_opt_str(data.get("user_id")),
            operator_id=_opt_str(data.get("operator_id")),
            sub_type=_opt_str(data.get("sub_type")),
            message_id=_opt_str(data.get("message_id")),
            duration=_opt_int(data.get("duration"), 0),
            target_id=_opt_str(data.get("target_id")),
        )

        file_info = data.get("file")
        if isinstance(file_info, dict):
            event.file_name = _opt_str(file_info.get("name"))
            event.file_size = _opt_int(file_info.get("size"), 0)

        return event


# ---------------------------------------------------------------------------
# 请求事件类型
# ---------------------------------------------------------------------------


class RequestType(Enum):
    """OneBot11 请求事件类型。"""

    FRIEND = "friend"        # 好友请求
    GROUP = "group"          # 入群请求
    UNKNOWN = "unknown"


@dataclass
class RequestEvent:
    """请求事件结构化数据。"""

    request_type: RequestType
    raw: dict[str, Any]

    user_id: str = ""
    group_id: str = ""
    comment: str = ""
    flag: str = ""
    sub_type: str = ""       # add / invite

    @classmethod
    def from_raw(cls, data: dict[str, Any]) -> RequestEvent:
        """从原始 OneBot11 事件安全构造。"""
        request_type_str = _opt_str(data.get("request_type"))
        try:
            request_type = RequestType(request_type_str)
        except ValueError:
            request_type = RequestType.UNKNOWN

        return cls(
            request_type=request_type,
            raw=data,
            user_id=_opt_str(data.get("user_id")),
            group_id=_opt_str(data.get("group_id")),
            comment=_opt_str(data.get("comment")),
            flag=_opt_str(data.get("flag")),
            sub_type=_opt_str(data.get("sub_type")),
        )
