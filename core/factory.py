"""协议工厂 — 确定性扫描协议目录、隔离命名空间导入与容错配置创建。"""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

from core.protocol import ProtocolAdapter

logger = logging.getLogger("msbot.factory")


def discover_protocols(protocol_dir: Path = Path("protocols")) -> dict[str, type]:
    """按目录名确定性排序扫描协议目录，发现所有 ProtocolAdapter 子类。"""
    discovered: dict[str, type] = {}

    if not protocol_dir.exists():
        return discovered

    for item in sorted(protocol_dir.iterdir(), key=lambda p: p.name):
        if item.name.startswith("_") or item.name.startswith("."):
            continue

        cls = _find_adapter_class(item, protocol_dir)
        if cls is not None:
            protocol_name = getattr(cls, "PROTOCOL_NAME", "")
            if protocol_name:
                discovered[protocol_name] = cls

    return discovered


def _find_adapter_class(path: Path, protocol_dir: Path) -> type | None:
    """从文件或包中查找 ProtocolAdapter 子类（不污染顶层 sys.modules）。"""
    module: Any = None

    if path.is_file() and path.suffix == ".py":
        mod_name = f"msbot_protocol_{path.stem}"
        spec = importlib.util.spec_from_file_location(mod_name, str(path))
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(mod_name, None)
            logger.exception("无法导入协议文件: %s", path)
            return None

    elif path.is_dir() and (path / "__init__.py").exists():
        parent_dir = protocol_dir.resolve().parent
        # 若在标准 protocols/ 包内，优先按 protocols.<name> 导入，避免遮蔽同名第三方库
        if (protocol_dir / "__init__.py").exists():
            parent_str = str(parent_dir)
            if parent_str not in sys.path:
                sys.path.insert(0, parent_str)
            mod_name = f"{protocol_dir.name}.{path.name}"
            try:
                module = importlib.import_module(mod_name)
            except Exception:
                logger.exception("无法导入协议包: %s", mod_name)
                return None
        else:
            mod_name = f"msbot_protocol_{path.name}"
            init_path = path / "__init__.py"
            spec = importlib.util.spec_from_file_location(
                mod_name, str(init_path), submodule_search_locations=[str(path)]
            )
            if spec is None or spec.loader is None:
                return None
            module = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = module
            try:
                spec.loader.exec_module(module)
            except Exception:
                sys.modules.pop(mod_name, None)
                logger.exception("无法导入协议包: %s", path)
                return None

    if module is None:
        return None

    for attr_name in dir(module):
        attr = getattr(module, attr_name, None)
        if (
            attr is not None
            and isinstance(attr, type)
            and issubclass(attr, ProtocolAdapter)
            and attr is not ProtocolAdapter
            and getattr(attr, "PROTOCOL_NAME", "")
        ):
            return attr

    return None


def _filter_init_kwargs(cls: type, config_data: dict[str, Any], name: str) -> dict[str, Any]:
    """过滤掉适配器 __init__ 不接受的未知配置键，避免多余字段导致崩溃。"""
    sig = inspect.signature(cls.__init__)
    params = sig.parameters
    accepts_var_kw = any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    if accepts_var_kw:
        return {k: v for k, v in config_data.items() if k != "enabled"}

    valid_keys = {
        k
        for k, p in params.items()
        if k != "self"
        and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }
    filtered: dict[str, Any] = {}
    ignored: list[str] = []
    for k, v in config_data.items():
        if k == "enabled":
            continue
        if k in valid_keys:
            filtered[k] = v
        else:
            ignored.append(k)
    if ignored:
        logger.warning("协议 %s 配置中存在未知字段已忽略: %s", name, ", ".join(ignored))
    return filtered


def create_protocol(
    config_dir: Path = Path("config"),
    protocol_dir: Path = Path("protocols"),
) -> ProtocolAdapter | None:
    """自动发现协议，生成默认配置，创建第一个已启用的适配器。"""
    adapters = discover_protocols(protocol_dir)
    if not adapters:
        logger.info("未发现任何协议适配器")
        return None

    for name, cls in adapters.items():
        config_path = config_dir / f"{name}.json"

        if not config_path.exists():
            _generate_default_config(cls, config_path)

        try:
            config_data = json.loads(config_path.read_text(encoding="utf-8"))
        except Exception:
            logger.exception("读取协议配置失败: %s", config_path)
            continue

        if not isinstance(config_data, dict):
            logger.error("协议配置不是 JSON 对象: %s", config_path)
            continue

        if config_data.get("enabled") is False:
            logger.info("协议 %s 已在配置中禁用 (enabled=false)，跳过", name)
            continue

        try:
            kwargs = _filter_init_kwargs(cls, config_data, name)
            adapter = cls(**kwargs)
            logger.info("已创建协议: %s", name)
            return adapter
        except Exception:
            logger.exception("创建协议适配器失败: %s", name)

    return None


def _generate_default_config(cls: type, config_path: Path) -> None:
    """从适配器构造函数签名生成默认配置文件（跳过 *args / **kwargs）。"""
    sig = inspect.signature(cls.__init__)
    defaults: dict[str, Any] = {}

    for param_name, param in sig.parameters.items():
        if param_name == "self":
            continue
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        if param.default is not inspect.Parameter.empty:
            defaults[param_name] = param.default
        else:
            defaults[param_name] = None

    config_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = config_path.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(defaults, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(tmp, config_path)
    logger.info("已生成协议默认配置: %s", config_path)
