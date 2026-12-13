"""日志系统 — 终端自适应彩色输出 + 按天轮转纯文本文件日志 + 过期清理。"""

from __future__ import annotations

import asyncio
import logging
import re
import sys
from datetime import datetime, timedelta
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from typing import Optional

from core.console import console

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def strip_ansi(text: str) -> str:
    """移除字符串中的所有 ANSI 转义序列。"""
    return _ANSI_RE.sub("", text)


# ---------------------------------------------------------------------------
# 彩色 Formatter
# ---------------------------------------------------------------------------


class ColorFormatter(logging.Formatter):
    """控制台彩色日志格式化器（自动适配终端颜色支持）。"""

    RESET = "\033[0m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    RED = "\033[31m"
    BLUE = "\033[34m"
    WHITE = "\033[37m"
    ORANGE = "\033[38;5;208m"
    LIGHT_BLUE = "\033[94m"

    LEVEL_COLORS = {
        "DEBUG": "\033[36m",
        "INFO": LIGHT_BLUE,
        "WARNING": YELLOW,
        "ERROR": RED,
        "CRITICAL": RED,
    }

    def __init__(self, *, use_color: Optional[bool] = None) -> None:
        super().__init__()
        self._use_color = use_color

    @property
    def color_enabled(self) -> bool:
        if self._use_color is not None:
            return self._use_color
        return console.enabled

    def _name_color(self, name: str) -> str:
        if name.startswith("msbot"):
            return self.WHITE
        if name in ("OneBot11",) or name.startswith("protocols."):
            return self.BLUE
        return self.ORANGE

    def format(self, record: logging.LogRecord) -> str:
        t = self.formatTime(record, "%H:%M:%S")
        raw_msg = record.getMessage()

        if not self.color_enabled:
            msg = f"{t} {record.levelname} [{record.name}]: {strip_ansi(raw_msg)}"
            if record.exc_info and record.exc_info[0] is not None:
                msg += f"\n{self.formatException(record.exc_info)}"
            return msg

        nc = self._name_color(record.name)
        lc = self.LEVEL_COLORS.get(record.levelname, self.WHITE)
        msg = (
            f"{self.GREEN}{t}{self.RESET} "
            f"{lc}{record.levelname}{self.RESET} "
            f"{nc}[{record.name}]{self.RESET}: "
            f"{self.WHITE}{raw_msg}{self.RESET}"
        )
        if record.exc_info and record.exc_info[0] is not None:
            msg += f"\n{self.RED}{self.formatException(record.exc_info)}{self.RESET}"
        return msg


# ---------------------------------------------------------------------------
# 文件 Formatter（剥离所有 ANSI 转义码）
# ---------------------------------------------------------------------------


class FileFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        t = self.formatTime(record, "%Y-%m-%d %H:%M:%S")
        clean_msg = strip_ansi(record.getMessage())
        msg = f"{t} [{record.name}] {record.levelname}: {clean_msg}"
        if record.exc_info and record.exc_info[0] is not None:
            msg += f"\n{strip_ansi(self.formatException(record.exc_info))}"
        return msg


# ---------------------------------------------------------------------------
# LoggerManager
# ---------------------------------------------------------------------------


class LoggerManager:
    """日志管理器 — 控制台/按天轮转文件双输出 + 过期日志清理。"""

    def __init__(self) -> None:
        self._log_dir: Optional[Path] = None
        self._retention_days: int = 7
        self._cleanup_task: Optional[asyncio.Task] = None

    def setup(
        self,
        log_dir: str = "logs",
        level: str = "INFO",
        retention_days: int = 7,
    ) -> None:
        self._log_dir = Path(log_dir)
        self._retention_days = max(1, int(retention_days))
        self._log_dir.mkdir(parents=True, exist_ok=True)

        root = logging.getLogger()
        root.setLevel(getattr(logging, level.upper(), logging.INFO))

        # 清除旧 handler 并正确 close() 防止泄露文件句柄
        for h in root.handlers[:]:
            if isinstance(h.formatter, (ColorFormatter, FileFormatter)):
                root.removeHandler(h)
                try:
                    h.close()
                except Exception:
                    pass

        # 控制台（自适应彩色）
        ch = logging.StreamHandler(sys.stdout)
        ch.setFormatter(ColorFormatter())
        root.addHandler(ch)

        # 文件（按天午夜轮转，自动保留 retention_days 天，纯文本无 ANSI 码）
        fh = TimedRotatingFileHandler(
            str(self._log_dir / "bot.log"),
            when="midnight",
            interval=1,
            backupCount=self._retention_days,
            encoding="utf-8",
        )
        fh.setFormatter(FileFormatter())
        root.addHandler(fh)

    def start_cleanup_task(self) -> None:
        """启动日志清理（首次立即清理一次，之后每 24 小时）。"""
        if self._cleanup_task is None or self._cleanup_task.done():
            self._cleanup_task = asyncio.create_task(
                self._cleanup_loop(), name="msbot_log_cleanup"
            )

    def stop_cleanup_task(self) -> None:
        if self._cleanup_task and not self._cleanup_task.done():
            self._cleanup_task.cancel()
        self._cleanup_task = None

    async def _cleanup_loop(self, interval_hours: int = 24) -> None:
        try:
            self._cleanup_old_logs()
            while True:
                await asyncio.sleep(interval_hours * 3600)
                self._cleanup_old_logs()
        except asyncio.CancelledError:
            pass
        except Exception:
            logging.getLogger("msbot").exception("日志清理任务异常")

    def _cleanup_old_logs(self) -> None:
        if not self._log_dir or not self._log_dir.exists():
            return

        cutoff = datetime.now() - timedelta(days=self._retention_days)
        cleaned = 0

        for f in self._log_dir.iterdir():
            if not f.is_file() or f.name == "bot.log":
                continue
            try:
                mtime = datetime.fromtimestamp(f.stat().st_mtime)
                if mtime < cutoff:
                    f.unlink()
                    cleaned += 1
            except OSError:
                pass

        if cleaned > 0:
            logging.getLogger("msbot").info("日志清理完成: 删除了 %d 个过期文件", cleaned)


# 便捷入口

_manager = LoggerManager()


def setup_logging(
    log_dir: str = "logs",
    level: str = "INFO",
    retention_days: int = 7,
) -> LoggerManager:
    _manager.setup(log_dir, level, retention_days)
    return _manager
