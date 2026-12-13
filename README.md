# MsBotNext

协议无关、插件驱动的模块化异步聊天机器人框架（Python 3.9+）。

## 核心特性

- **多平台通用接口 + 协议扩展注册**：`core/protocol.py` 定义跨平台最小通用接口，平台特有能力（如 OneBot11 的合并转发 `forward`）由协议层通过 `register_extension()` 注册进框架，不支持该能力的平台通过 `ctx.reply_forward()` 自动降级纯文本回复。
- **内置 OneBot11 WebSocket 协议层**：支持数组/字符串双格式消息、自动缓存机器人 `self_id`/`self_name`、Ping/Pong 僵死连接探测、大包支持（16 MiB）、断连快速清理挂起请求，配合框架层指数退避重连（`5s → 60s`）。
- **模块化插件系统**：支持单文件与包目录插件，自动生成并深合并配置、完整子模块热重载（含 `.pyc` 缓存刷新）、`PLUGIN_PRIORITY` 优先级路由与并发限流。
- **声明式 `@command` + 自由监听共存**：框架内置命令统一 `#` 前缀（`#help` / `#commands` / `#plugins` / `#status` / `#jobs` / `#reloadconfig`）；插件命令默认 `/` 前缀，也可自定义前缀或重写 `on_message(ctx)` 自由监听。
- **标准身份角色查询**：提供统一的 `SUPER_ADMIN` / `GROUP_OWNER` / `GROUP_ADMIN` / `GROUP_MEMBER` 多平台角色查询接口（带 60s 缓存）。
- **零依赖异步定时任务框架**：`core/scheduler.py` 原生支持 `interval`（固定间隔+抖动）、`daily`（每日定时）、5 字段 `cron` 与 `once`（一次性），按插件生命周期自动清理，支持 `#jobs` 实时查看。
- **日志与运行稳定**：按天轮转文件日志（剥离 ANSI 乱码）、Windows VT100 控制台彩色自适应、原子配置写入与优雅停机。

## 快速开始

```bash
pip install websockets
python main.py
```

首次运行会在 `config/` 自动生成默认配置，也可参考：
- `config/bot.example.json` → 复制为 `config/bot.json` 填写 `super_admins`
- `config/onebot11.example.json` → 复制为 `config/onebot11.json` 填写 `ws_url` 与 `access_token`

## 目录结构

```text
MsBotNext/
├── main.py                  # 启动入口
├── core/                    # 核心框架
│   ├── bot.py               # 生命周期、重连退避、并发限流、热重载
│   ├── plugin.py            # Plugin 基类、@command 装饰器、插件管理器
│   ├── protocol.py          # 多平台协议抽象与扩展注册机制
│   ├── context.py           # 协议无关消息上下文与 reply_forward 降级
│   ├── roles.py             # 标准身份角色查询接口
│   ├── scheduler.py         # 纯 asyncio 定时任务框架
│   ├── commands.py          # 框架内置 # 前缀命令
│   ├── events.py            # 异步 EventBus
│   ├── router.py            # 处理器链路由器
│   ├── registry.py          # 命令注册表
│   ├── filter.py            # 群白/黑名单过滤器
│   ├── factory.py           # 协议自动发现工厂
│   ├── config.py            # 原子 JSON 配置管理
│   ├── logger.py            # 按天轮转日志系统
│   └── console.py           # 终端彩色与 Banner
├── protocols/
│   └── onebot11/            # OneBot11 WebSocket 协议实现与 forward 扩展
├── plugins/                 # 用户插件目录
├── docs/                    # 插件与协议开发文档
└── tests/                   # 核心框架与协议层单元测试
```

## 文档与测试

- 插件开发指南：[docs/plugin-dev.md](docs/plugin-dev.md)
- 协议开发指南：[docs/protocol-dev.md](docs/protocol-dev.md)
- 运行单元测试：

```bash
pip install pytest pytest-asyncio
python -m pytest tests -v
```
