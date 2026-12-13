"""控制台美化 — ANSI 颜色（支持 Windows VT100 自动开启）+ 对齐的 Banner + 启动信息。"""

from __future__ import annotations

import os
import sys


def _enable_windows_vt_mode() -> bool:
    """在 Windows 控制台开启 ENABLE_VIRTUAL_TERMINAL_PROCESSING (VT100 ANSI 颜色)。"""
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        STD_OUTPUT_HANDLE = -11
        ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
        handle = kernel32.GetStdHandle(STD_OUTPUT_HANDLE)
        if not handle or handle == -1:
            return False
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        if mode.value & ENABLE_VIRTUAL_TERMINAL_PROCESSING:
            return True
        return bool(kernel32.SetConsoleMode(handle, mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING))
    except Exception:
        return False


class Console:
    """控制台颜色工具。不支持颜色时自动降级为纯文本。"""

    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"

    COLORS = {
        "BLACK": "\033[30m",
        "RED": "\033[31m",
        "GREEN": "\033[32m",
        "YELLOW": "\033[33m",
        "BLUE": "\033[34m",
        "MAGENTA": "\033[35m",
        "CYAN": "\033[36m",
        "WHITE": "\033[37m",
    }

    def __init__(self) -> None:
        self._enabled = self._detect()

    @property
    def enabled(self) -> bool:
        return self._enabled

    def _detect(self) -> bool:
        if os.environ.get("NO_COLOR"):
            return False
        if os.environ.get("FORCE_COLOR"):
            return True

        if sys.platform == "win32":
            # Windows 10/11 PowerShell / cmd.exe 开启 VT100 彩色支持
            if _enable_windows_vt_mode():
                return True
            if (
                os.environ.get("WT_SESSION")
                or os.environ.get("TERM")
                or os.environ.get("ConEmuPID")
                or os.environ.get("ANSICON")
                or os.environ.get("TERM_PROGRAM")
                or os.environ.get("PYCHARM_HOSTED")
            ):
                return True
            return hasattr(sys.stdout, "isatty") and sys.stdout.isatty()

        return hasattr(sys.stdout, "isatty") and sys.stdout.isatty()

    def c(self, text: str, color: str) -> str:
        """给文本上色。color 为颜色名（如 "GREEN"、"RED"）。"""
        code = self.COLORS.get(color.upper())
        if not self._enabled or not code:
            return text
        return f"{code}{text}{self.RESET}"

    def bold(self, text: str) -> str:
        return f"{self.BOLD}{text}{self.RESET}" if self._enabled else text

    def dim(self, text: str) -> str:
        return f"{self.DIM}{text}{self.RESET}" if self._enabled else text


# 全局单例
console = Console()


# === 启动信息打印 ===


def format_banner_lines(version: str = "1.0.0") -> list[str]:
    """生成左右边框严格对齐的 Banner 行（先按可见宽度补齐再着色）。"""
    c = console
    w = 45
    border = "+" + "=" * w + "+"
    bar = c.c("|", "CYAN")

    line1 = f"  MsbotNext v{version}".ljust(w)
    line2 = "  Modular Bot Framework".ljust(w)
    line3 = "  Protocol-agnostic & Plugin-driven".ljust(w)

    return [
        f"  {c.c(border, 'CYAN')}",
        f"  {bar}{c.bold(line1)}{bar}",
        f"  {bar}{c.dim(line2)}{bar}",
        f"  {bar}{c.dim(line3)}{bar}",
        f"  {c.c(border, 'CYAN')}",
    ]


def print_banner(version: str = "1.0.0") -> None:
    """打印启动 Banner。"""
    print()
    for line in format_banner_lines(version):
        print(line)
    print()


def print_startup_section(title: str) -> None:
    print(f"  {console.c('+--', 'CYAN')} {console.bold(title)}")


def print_startup_item(label: str, value: str, value_color: str = "WHITE") -> None:
    c = console
    print(f"  {c.c('|', 'CYAN')}  {c.dim(label + ':')} {c.c(value, value_color)}")


def print_startup_end() -> None:
    print(f"  {console.c('+--', 'CYAN')}")
