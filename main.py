"""MsbotNext 入口。"""

from __future__ import annotations

import asyncio
import io
import logging
import sys
from pathlib import Path

from core.config import BotConfig
from core.console import (
    print_banner,
    print_startup_end,
    print_startup_item,
    print_startup_section,
)
from core.factory import create_protocol
from core.logger import setup_logging


def _configure_windows_utf8() -> None:
    """安全配置 Windows 控制台 UTF-8 输出，不影响测试或无控制台环境。"""
    if sys.platform != "win32":
        return
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is None:
            continue
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
                continue
            except Exception:
                pass
        buf = getattr(stream, "buffer", None)
        if buf is not None:
            try:
                setattr(
                    sys,
                    stream_name,
                    io.TextIOWrapper(buf, encoding="utf-8", errors="replace"),
                )
            except Exception:
                pass


async def main() -> None:
    _configure_windows_utf8()
    config_dir = Path("config")
    data_dir = Path("data")

    # 加载框架配置
    config = BotConfig.load(config_dir / "bot.json")

    # 日志系统
    log_mgr = setup_logging(
        log_dir="logs", level="INFO", retention_days=config.log_retention_days
    )
    log = logging.getLogger("msbot")

    # Banner
    print_banner(version="2.0.1")

    # 自动发现协议，生成默认配置，创建适配器
    protocol = create_protocol(config_dir=config_dir, protocol_dir=Path("protocols"))

    # 创建 Bot
    from core.bot import Bot

    bot = Bot(
        protocol=protocol,
        plugin_dir=Path("plugins"),
        config=config,
        config_dir=config_dir,
        data_dir=data_dir,
    )

    # 启动信息
    print_startup_section("MsbotNext 配置")
    if bot.protocol:
        print_startup_item("协议", bot.protocol.display_name, "CYAN")
    else:
        print_startup_item("协议", "未配置", "DIM")
    print_startup_item("插件目录", str(bot.plugin_manager._plugin_dir), "WHITE")
    print_startup_item("超级管理员", ", ".join(config.super_admins) or "无", "YELLOW")
    filter_mode = {0: "关闭", 1: "白名单", 2: "黑名单"}.get(config.group_filter_mode, "未知")
    print_startup_item("群过滤", filter_mode, "WHITE")
    print_startup_item("日志保留", f"{config.log_retention_days} 天", "DIM")
    print_startup_end()

    # 日志清理
    log_mgr.start_cleanup_task()

    # 启动
    try:
        await bot.start()
    except asyncio.CancelledError:
        log.info("任务被取消")
    except KeyboardInterrupt:
        log.info("键盘中断")
    except Exception:
        log.exception("主程序异常")
    finally:
        await bot.stop()
        log_mgr.stop_cleanup_task()
        log.info("Bot 已完全退出")


if __name__ == "__main__":
    asyncio.run(main())
