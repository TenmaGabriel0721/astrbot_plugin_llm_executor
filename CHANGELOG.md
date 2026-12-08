# 更新日志

## [1.3.2] - 2026-12-09

### Fixed

- Send each command result before resuming interactive handlers, so selection prompts reach users before the command waits for their response.
- Close the actual command generator on failure or cancellation before restoring the original event, including on AstrBot versions without the corresponding core cleanup fix.
- Isolate the command's result and stop state from the caller and restore them after execution.

### Changed

- Mark command-filter validation as an executor invocation so compatible wake-prefix filters can distinguish it from incoming chat activation.
- Simplify command parameter and command-list descriptions while preserving the approved `execute_command` description.

---

## [1.3.1] - 2026-12-09

### Changed

- Simplify the `execute_command` tool description to support requests from users or the Bot itself, document optional command lookup and execution identities, and state support for AstrBot administrator commands.

---

## [1.3.0] - 2026-07-29

### 新增

- 支持 QQ 官方 Bot WebSocket 和 Webhook，兼容非数字 OpenID、`At` 用户与按平台 Bot 身份。
- 官方 Bot 下自动将 `Node`/`Nodes` 合并转发降级为普通消息，并按 3900 字分段。

### 修复

- 按当前 profile 的 `plugin_set`、目标插件 `support_platforms` 和处理器平台/会话过滤器列出可执行指令，避免官方 Bot 误列或调用 OneBot 专用指令。
- 使用当前会话对应的 AstrBot 配置校验管理员权限。
- `as_bot=true` 为下游插件提供隔离的身份消息副本，不破坏 QQ 官方 Bot 回复所需的原始 OpenID 路由。

---

## [1.2.1] - 2026-06-30

### 修复

- 兼容 AstrBot 新版 LLM 工具调用传入的 `ContextWrapper`，自动解包真实消息事件，避免 `execute_command` 和 `list_executable_commands` 访问 `message_str` 时报错。

---

## [1.2.0] - 2026-05-27

### ✨ 新增功能

- **Bot 框架管理员身份执行**：当 `as_bot=true` 且 `bot_user_id` 已加入 AstrBot 框架 `admins_id` 时，允许 Bot 以自身管理员身份执行管理员权限指令。
- **原生过滤器校验**：执行目标指令前复用 AstrBot 指令过滤器与参数解析，减少绕过自定义 filter、事件类型限制和参数解析差异的问题。
- **事件状态安全恢复**：执行完成或异常时统一恢复 `message_str`、消息链、发送者、原始消息、role 和事件结果，避免污染原事件。

### 🔒 安全策略

- 普通非管理员指令按用户意图执行，默认代理用户，明确要求 Bot 自己参与时可使用 `as_bot=true`。
- 管理员权限指令需要更严格判断；非管理员用户只有在可信、目标明确、操作低风险且明确要求 Bot 处理时，才建议使用 `as_bot=true`。
- 重启、关闭、停止、更新、重载、删除、清空、重置、权限变更、群发、广播、@全体等高影响管理员指令默认不建议自动执行。

### 📝 文档更新

- 更新工具描述，补充普通指令与管理员指令的执行策略。
- 更新 README 与 Bot 自身执行说明，补充 `admins_id` 配置要求和高影响操作限制。

---

## [1.1.0] - 2026-01-03

### ✨ 新增功能

- **Bot 自身执行模式**：新增 `as_bot` 参数，支持 Bot 以自己的身份执行指令
  - `as_bot=false`（默认）：代理用户执行，使用用户的身份和账户
  - `as_bot=true`：Bot 自己执行，使用 Bot 自己的身份和账户
  
- **Bot 用户 ID 配置**：新增 `bot_user_id` 配置项
  - 用于标识 Bot 的用户 ID
  - 默认值为 `"bot_self"`
  - 可配置为 Bot 的 QQ 号或其他唯一标识

### 🔧 技术改进

- 实现了事件发送者 ID 的动态替换机制
- 在执行指令时临时修改 `event.unified_msg_origin.sender.user_id`
- 执行完成后自动恢复原始发送者 ID
- 返回结果中添加 `executed_as` 字段标识执行身份

### 📝 文档更新

- 更新 `README.md`，添加 Bot 自身执行功能说明
- 新增 `BOT_SELF_EXECUTION.md` 详细使用指南
- 更新配置文件 `_conf_schema.json`
- 更新插件版本号和描述

### 🎮 使用场景

Bot 现在可以：
- 在钓鱼游戏中拥有自己的账户
- 与用户一起玩游戏
- 进行交易和转账
- 参与竞争和挑战
- 更自然地参与对话互动

### 📋 API 变更

#### execute_command 工具函数

新增参数：
```python
as_bot (boolean, 可选): 是否以Bot自己的身份执行指令（默认false）
```

返回值新增字段：
```json
{
    "executed_as": "bot" // "bot" 或 "user"
}
```

### 🔍 示例

```python
# 代理用户钓鱼
execute_command(command="钓鱼")
execute_command(command="钓鱼", as_bot=false)

# Bot 自己钓鱼
execute_command(command="钓鱼", as_bot=true)

# Bot 查看自己的背包
execute_command(command="背包", as_bot=true)

# Bot 给用户转账
execute_command(command="转账", args="@user 100", as_bot=true)
```

### ⚠️ 注意事项

- Bot 需要先注册才能执行需要账户的指令
- Bot 的账户与所有用户完全独立
- 确保 `bot_user_id` 配置正确且唯一
- 某些老旧插件可能不支持此功能

---

## [1.0.0] - 初始版本

### 🎉 首次发布

- 支持 LLM 代理执行 Bot 指令
- 支持 `execute_command` 工具函数
- 支持 `list_executable_commands` 工具函数
- 支持白名单和黑名单控制
- 支持管理员指令权限控制
- 支持管理员用户列表配置
- 支持特殊参数（`at_qq_list`、`reply_image_url`）
- 自动缓存指令处理器
