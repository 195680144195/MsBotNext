"""OneBot11 消息格式化 — 仅用于控制台显示，支持 @全体成员 与终端颜色自适应。"""

from __future__ import annotations

import re
from typing import Optional

from core.console import console

# ANSI 颜色
_CYAN = "\033[36m"
_MAGENTA = "\033[35m"
_GREEN = "\033[32m"
_YELLOW = "\033[33m"
_BLUE = "\033[34m"
_RED = "\033[31m"
_RESET = "\033[0m"
_DIM = "\033[2m"

# CQ 码类型 → (中文标签, 颜色)
_CQ_MAP: dict[str, tuple[str, str]] = {
    "image":      ("图片", _GREEN),
    "face":       ("表情", _YELLOW),
    "emoji":      ("表情", _YELLOW),
    "mface":      ("表情", _YELLOW),
    "marketface": ("表情", _YELLOW),
    "video":      ("视频", _MAGENTA),
    "audio":      ("语音", _MAGENTA),
    "record":     ("语音", _MAGENTA),
    "file":       ("文件", _CYAN),
    "reply":      ("回复", _DIM),
    "forward":    ("转发", _BLUE),
    "share":      ("链接", _BLUE),
    "contact":    ("名片", _CYAN),
    "location":   ("位置", _CYAN),
    "music":      ("音乐", _MAGENTA),
    "dice":       ("骰子", _YELLOW),
    "rps":        ("猜拳", _YELLOW),
    "shake":      ("戳一戳", _RED),
    "poke":       ("戳一戳", _RED),
    "gift":       ("礼物", _YELLOW),
    "json":       ("卡片", _DIM),
    "xml":        ("卡片", _DIM),
    "cardimage":  ("卡片", _DIM),
}


def clean_cq(
    msg: str,
    user_names: Optional[dict[str, str]] = None,
    *,
    colored: Optional[bool] = None,
) -> str:
    """将 CQ 码替换为简短可读的 [CQ:标签] 格式，用于控制台/日志显示。"""
    text = msg if isinstance(msg, str) else str(msg)
    names = user_names or {}
    use_color = console.enabled if colored is None else colored

    def _wrap(tag: str, color: str) -> str:
        return f"{color}{tag}{_RESET}" if use_color else tag

    def _replace(m: re.Match) -> str:
        cq_type = m.group(1)
        full = m.group(0)

        if cq_type == "at":
            qq_match = re.search(r"qq=([^,\]]+)", full)
            raw_qq = qq_match.group(1).strip() if qq_match else ""
            if raw_qq.lower() == "all":
                display = "全体成员"
            elif raw_qq:
                display = names.get(raw_qq, raw_qq)
            else:
                display = "某人"
            return _wrap(f"[CQ:@{display}]", _CYAN)

        label, color = _CQ_MAP.get(cq_type, (cq_type, _DIM))
        return _wrap(f"[CQ:{label}]", color)

    return re.sub(r"\[CQ:(\w+)[^\]]*\]", _replace, text)
