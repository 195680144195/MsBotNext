# MsbotNext 协议开发文档 (v2.0.1)

## 概述

MsbotNext 采用多平台解耦架构（支持 OneBot11 及后续接入 QQ 官方 Bot 等新平台），启动时由 `core/factory.py` 扫描 `protocols/` 目录自动发现并创建已启用的适配器（不支持运行时热切协议，确保连接状态与生命周期清晰稳定）。

---

## 1. 通用接口（`core/protocol.py`）

所有协议适配器继承 `ProtocolAdapter`，必须实现通用最小集合：

| 成员 | 说明 |
|------|------|
| `PROTOCOL_NAME: str` | 协议唯一标识（如 `"onebot11"`、`"qq_official"`），对应 `config/<name>.json` |
| `connected -> bool` | 当前连接状态 |
| `connect()` / `disconnect()` | 建立与断开平台连接 |
| `recv() -> AsyncIterator[MessageContext]` | 持续产出标准化的 `MessageContext` |
| `send_group_message(group_id, message, **kwargs)` | 发送群/频道消息 |
| `send_private_message(user_id, message, **kwargs)` | 发送私聊消息 |

### 推荐实现的标准通用接口

| 成员 | 说明 |
|------|------|
| `self_id` / `self_name` | 连接后缓存的机器人自身 ID 与昵称（`self._self_id` / `self._self_name`） |
| `get_member_role(group_id, user_id) -> str` | 返回标准群角色 `"owner"` / `"admin"` / `"member"`，供 `core/roles.py` 调用 |
| `supports_name_resolution -> bool` | 是否支持群名/用户名解析（配合 `get_group_name` / `get_user_name`） |
| `format_for_log(message, user_names=None) -> str` | 控制台日志美化 |

---

## 2. 协议特有扩展注册机制（Extensions）

平台特有能力（如 OneBot11 的合并转发、QQ 官方 Bot 的 Markdown 按钮卡片等）**不写死在通用基类**，而是由协议层自行实现并通过 `register_extension(name, ext)` 注册进框架：

```python
# protocols/onebot11/adapter.py
self.register_extension("forward", OneBot11ForwardExtension(self))

# 插件侧多平台安全调用
if ctx.has_extension("forward"):
    fwd = ctx.get_extension("forward")
    node = fwd.make_node("内容")
    await fwd.reply_forward(ctx, [node])

# 或直接调用多平台降级封装（不支持合并转发的平台自动拼纯文本）
await ctx.reply_forward(["第一段", "第二段"])
```

---

## 3. OneBot11 适配器增强特性

- **自动缓存登录账号**：收到首包 `self_id` 或拉取 `get_login_info()` 后自动填充 `protocol.self_id` / `protocol.self_name`。
- **僵死连接探测**：默认启用 WebSocket Ping/Pong（`ping_interval=30s`、`ping_timeout=15s`）并配合框架层指数退避重连（`5s → 10s → 20s → 上限 60s`）。
- **大包与容错**：默认 `max_size=16MiB`，同时兼容数组与字符串 CQ 码消息格式，防御 `null` 字段与正常断连状态清理。
- **已注册扩展**：`"forward"`（`OneBot11ForwardExtension`，提供 `make_node`、`send_group_forward`、`send_private_forward`、`reply_forward`）。
