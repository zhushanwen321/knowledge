# 09 - 核心系统 - Hooks 系统

## 概述

Hooks 系统是 Codex CLI 的外部扩展机制，允许用户在 Agent 生命周期的关键节点注入自定义命令。系统以独立 crate `codex-rs/hooks` 实现（约 5,500 行），核心集成层位于 `codex-rs/core/src/hook_runtime.rs`（约 380 行）。

Hooks 系统的设计参考了 Claude Code 的 Hooks 规范，但做了差异化的取舍：Codex 只实现了 Command 类型 Hook，不支持 Prompt 和 Agent 类型；对 Hook 输出的协议也做了严格裁剪，只保留自己能处理的子集。

## 架构总览

```text
                    hooks.json 配置文件
                          |
                    +-----------+
                    | discovery | --- 发现 + 解析 handlers
                    +-----------+
                          |
                    +-----------+
                    | registry  | --- Hooks 注册表（对外入口）
                    +-----------+
                          |
               +----------+-----------+
               |                      |
        ClaudeHooksEngine      legacy notify_hook
        (新引擎，5种事件)      (兼容旧版通知机制)
               |
    +----+-----+-----+------+------+
    |    |     |     |      |      |
   SS  PreT  PostT  UPS   Stop  dispatch
  (事件处理模块，各自独立)
               |
        +------------+
        | dispatcher | --- 选择 + 并行执行 handlers
        +------------+
               |
        +--------------+
        | command_runner| --- 子进程管理 + 超时
        +--------------+
               |
        +--------------+
        | output_parser | --- 解析 Hook 输出 JSON
        +--------------+
```

源码路径：
- `codex-rs/hooks/src/` - Hooks crate 根目录
- `codex-rs/hooks/src/engine/` - 执行引擎
- `codex-rs/hooks/src/events/` - 各事件的请求/结果/解析逻辑
- `codex-rs/hooks/src/schema.rs` - JSON Schema 定义和 Wire 协议类型
- `codex-rs/core/src/hook_runtime.rs` - 核心层集成

## Hook 类型体系

### 五种 Hook 事件

Codex 支持 5 种 Hook 事件点，定义在 `HookEventNameWire` 枚举中（`schema.rs`）：

| 事件 | 触发时机 | Matcher 支持 | 能力 |
|------|---------|-------------|------|
| **SessionStart** | 会话启动/恢复/清除 | 支持（匹配 source） | 注入额外上下文、停止会话 |
| **PreToolUse** | 工具执行前 | 支持（匹配工具名） | 阻止工具执行、注入权限决策 |
| **PostToolUse** | 工具执行后 | 支持（匹配工具名） | 阻止后续流程、注入反馈、添加上下文 |
| **UserPromptSubmit** | 用户提交 prompt 后 | 不支持 | 阻止 prompt、注入上下文 |
| **Stop** | Agent 准备停止时 | 不支持 | 阻止停止、注入续行 prompt |

### Handler 类型（只实现了 Command）

配置文件支持声明三种 Handler 类型（`config.rs`）：

```rust
pub(crate) enum HookHandlerConfig {
    Command { command, timeout_sec, async, status_message },
    Prompt {},
    Agent {},
}
```

但实际只有 `Command` 被实现。`Prompt` 和 `Agent` 类型在发现阶段会被跳过并生成 warning。这说明 Codex 在配置格式上兼容 Claude Code 规范，但执行能力是子集。

### Matcher 匹配模式

Matcher 用于精细控制 Hook 触发范围，实现在 `events/common.rs`：

**三种匹配模式**：

1. **通配符** `*` 或空字符串：匹配所有
2. **正则表达式**：标准 regex 语法（如 `^Bash$`、`Edit|Write`）
3. **省略**（None）：匹配所有

**按事件的 Matcher 策略**：

```rust
pub(crate) fn matcher_pattern_for_event(
    event_name: HookEventName,
    matcher: Option<&str>,
) -> Option<&str> {
    match event_name {
        PreToolUse | PostToolUse | SessionStart => matcher,
        UserPromptSubmit | Stop => None,  // 这两种事件忽略 matcher
    }
}
```

设计意图：PreToolUse/PostToolUse 需要按工具名过滤（Bash vs Edit vs Write），SessionStart 需要按来源过滤（startup/resume/clear）。而 UserPromptSubmit 和 Stop 没有合理的匹配维度，所以直接忽略 matcher。

### 配置文件格式

Hook 配置从 `hooks.json` 文件加载，位于配置层目录下（如 `~/.codex/hooks.json`、项目 `.codex/hooks.json`）：

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "^Bash$",
        "hooks": [
          {
            "type": "command",
            "command": "python3 check_command.py",
            "timeout": 30
          }
        ]
      }
    ],
    "PostToolUse": [...],
    "SessionStart": [...],
    "UserPromptSubmit": [...],
    "Stop": [...]
  }
}
```

每个事件下是一个 `MatcherGroup` 数组，每个 group 包含可选的 matcher 和一组 hooks。这种结构允许为同一事件注册多个 matcher 规则，每个规则下有多个 handler。

## Hook 运行时

### 三层架构

Hooks 运行时分为三层：

**第一层：Registry（`registry.rs`）**

`Hooks` 结构是对外的统一入口。它持有两套机制：
- `ClaudeHooksEngine`：新的配置驱动 Hook 引擎
- `after_agent`：旧版 legacy notify hook 列表

Registry 对每个事件类型提供 `preview_*()` 和 `run_*()` 方法。preview 用于在执行前展示将要运行的 Hook 列表，run 是实际执行。

**第二层：Engine（`engine/mod.rs`）**

`ClaudeHooksEngine` 是核心引擎，负责：
- 初始化时通过 `discovery` 发现所有配置的 handler
- 缓存 handler 列表和警告信息
- 将各事件的 preview/run 调用委托给对应的事件模块

**第三层：Event Modules（`events/*.rs`）**

每个事件有独立的模块，包含：
- `Request` 结构：事件触发时的输入数据
- `Outcome` 结构：Hook 执行后的聚合结果
- `preview()` 函数：生成预览摘要
- `run()` 函数：执行流程（序列化输入 -> 选择 handler -> 执行 -> 解析输出 -> 聚合）

### 发现机制（Discovery）

`discovery.rs` 负责从配置层栈中发现和解析 Hook 配置：

1. 遍历 `ConfigLayerStack` 的所有层（从低优先级到高优先级）
2. 在每层的配置目录下查找 `hooks.json` 文件
3. 解析 JSON 为 `HooksFile` 结构
4. 对每个事件的每个 MatcherGroup 提取 handler
5. 验证 matcher 的正则合法性
6. 跳过未支持的类型（async/prompt/agent）并生成 warning

每个被接受的 handler 被包装为 `ConfiguredHandler`，包含：
- 事件名、matcher、命令、超时、状态消息
- 来源文件路径（用于诊断）
- 显示顺序号（用于保持声明顺序）

### 执行流程

以 PreToolUse 为例，完整执行流程如下：

```text
1. hook_runtime.rs 构造 PreToolUseRequest
   |
2. registry.preview_pre_tool_use() -> 生成 HookRunSummary 列表
   |
3. hook_runtime.rs 发送 HookStarted 事件到前端
   |
4. registry.run_pre_tool_use()
   |
   +-- 4a. dispatcher::select_handlers() --- 按 matcher 筛选
   |
   +-- 4b. 序列化 PreToolUseCommandInput 为 JSON
   |
   +-- 4c. dispatcher::execute_handlers() --- 并行执行所有匹配的 handler
         |
         +-- command_runner::run_command() --- 为每个 handler 启动子进程
               |
               +-- 构建 shell 命令
               +-- 将 input JSON 写入 stdin
               +-- 等待输出（带超时）
               +-- 收集 stdout/stderr/exit_code
   |
   +-- 4d. parse_completed() --- 解析每个 handler 的执行结果
         |
         +-- 退出码 0：尝试解析 stdout JSON
         +-- 退出码 2：将 stderr 视为阻塞原因
         +-- 其他退出码：视为失败
   |
   +-- 4e. 聚合所有 handler 的结果
         |
         +-- should_block = any(handler.should_block)
         +-- block_reason = first(handler.block_reason)
   |
5. hook_runtime.rs 发送 HookCompleted 事件到前端
   |
6. 返回 PreToolUseOutcome { should_block, block_reason }
```

## Hook 执行策略

### 并行执行

`dispatcher::execute_handlers()` 使用 `futures::future::join_all` 并行执行所有匹配的 handler：

```rust
pub(crate) async fn execute_handlers<T>(
    shell: &CommandShell,
    handlers: Vec<ConfiguredHandler>,
    input_json: String,
    cwd: &Path,
    turn_id: Option<String>,
    parse: fn(...) -> ParsedHandler<T>,
) -> Vec<ParsedHandler<T>> {
    let results = join_all(
        handlers.iter()
            .map(|handler| run_command(shell, handler, &input_json, cwd))
    ).await;
    // 解析结果...
}
```

这是一个重要的设计决策：同一事件的所有 handler 并行运行，而非串行。这意味着 handler 之间没有依赖关系，也不会相互阻塞。从聚合逻辑可以看出，`should_block` 取 any（任一 handler 阻塞则整体阻塞），`stop_reason` 取第一个非空值。

### 超时处理

每个 handler 有独立的超时设置（`timeout_sec`），默认 600 秒（10 分钟），最小值为 1 秒：

```rust
let timeout_duration = Duration::from_secs(handler.timeout_sec);
match timeout(timeout_duration, child.wait_with_output()).await {
    // 超时时返回 error 字段包含 "hook timed out after Xs"
}
```

超时后子进程会被自动清理（`kill_on_drop(true)` 确保进程不会泄漏）。

### 子进程管理

`command_runner.rs` 的实现细节：

1. 使用 `tokio::process::Command` 异步执行子进程
2. stdin 通过 pipe 写入 input JSON，然后关闭
3. stdout 和 stderr 通过 pipe 捕获
4. `kill_on_drop(true)` 保证即使超时也能清理进程
5. 在 cwd 指定的工作目录下执行

Shell 选择逻辑：
- 如果配置了自定义 shell program，使用它
- 否则使用 `$SHELL -lc`（Unix）或 `%COMSPEC% /C`（Windows）

### 退出码语义

Hook 命令的退出码有特定含义：

| 退出码 | 含义 | 行为 |
|--------|------|------|
| 0 | 成功 | 解析 stdout（JSON 或纯文本） |
| 2 | 阻塞（协议约定） | 使用 stderr 内容作为阻塞/反馈原因 |
| 其他 | 失败 | 记录错误，不阻塞 |

退出码 2 是一个巧妙的快捷通道：无需构造 JSON 输出，只需将原因写入 stderr 并退出码 2 即可实现阻塞。这降低了简单 Hook 脚本的编写门槛。

### 输出解析策略

Hook 输出的解析逻辑（`output_parser.rs`）区分多种情况：

**stdout 为空**：视为成功但无操作（noop）

**stdout 是合法 JSON 对象**：
- 解析为对应事件的 Wire 类型
- 提取通用字段（continue、stopReason、suppressOutput、systemMessage）
- 提取事件特定字段（decision、reason 等）

**stdout 以 `{` 或 `[` 开头但非合法 JSON**：
- 视为失败（避免将损坏的 JSON 误当作纯文本上下文）

**stdout 是纯文本**（不以 `{` 或 `[` 开头）：
- SessionStart/UserPromptSubmit：作为额外上下文注入给模型
- PreToolUse/PostToolUse/Stop：忽略（这些事件的纯文本输出无意义）

### 错误处理与容错

Hook 系统采用"失败开放"（fail-open）策略：

1. **Hook 执行失败**：不阻塞主流程，记录错误事件
2. **序列化失败**：返回空结果的 Outcome，不崩溃
3. **不支持的输出字段**：标记为 Failed 状态，记录错误原因，但不影响其他 handler
4. **Matcher 非法正则**：在发现阶段跳过该 handler 并生成 warning

这种策略确保 Hook 系统的故障不会导致核心 Agent 功能不可用。

## Hook 的安全模型

### 影响能力分级

不同 Hook 事件对核心流程的影响能力不同：

**最强影响 - PreToolUse**：
- 可以阻止工具执行（`decision: block` 或 `permissionDecision: deny`）
- 可以覆盖权限决策
- 不支持 `approve` 决策（这是一个安全限制：Hook 不能绕过权限系统自动批准）

**中等影响 - Stop**：
- 可以阻止 Agent 停止（`decision: block`）
- 阻止时注入续行 prompt，让 Agent 继续工作
- 这是实现"无限循环 Agent"的机制之一

**中等影响 - UserPromptSubmit**：
- 可以阻止用户 prompt 被提交
- 可以注入额外上下文给模型

**弱影响 - PostToolUse / SessionStart**：
- PostToolUse 可以注入反馈和额外上下文
- SessionStart 只能注入额外上下文或停止会话
- 不能修改工具的执行结果

### 不支持的操作（安全限制）

源码中明确标记了多个"不支持"的输出字段，使用这些字段会导致 Hook 被标记为 Failed：

- `PreToolUse` 不支持 `decision: approve` -- Hook 不能自动批准需要权限的操作
- `PreToolUse` 不支持 `permissionDecision: allow/ask` -- 只允许 deny
- `PreToolUse` 不支持 `updatedInput` -- 不能篡改工具输入
- `PreToolUse` 不支持 `additionalContext` -- 不能注入额外上下文
- `PostToolUse` 不支持 `updatedMCPToolOutput` -- 不能篡改 MCP 工具输出
- `PreToolUse` 不支持 `suppressOutput`、`continue: false`、`stopReason` -- 不能控制流程

这些限制的意图是：Hook 的角色是"守卫"（可以拒绝），而不是"修改器"（不能篡改数据或绕过安全检查）。

### 阻塞必须提供原因

所有阻塞决策（block/deny）必须附带非空的 reason，否则会被视为无效输出。这确保了 Hook 阻塞操作时始终有可追溯的原因。

## 核心层集成（hook_runtime.rs）

`hook_runtime.rs` 是 Hooks 系统与 Codex 核心引擎之间的桥梁。

### 与 Session 和 TurnContext 的集成

所有 Hook 执行都通过 `Session` 和 `TurnContext` 上下文：

- `Session` 持有 `Hooks` 实例，提供 `hooks()` 方法
- `TurnContext` 提供当前 turn 的 ID、工作目录、模型信息、权限模式
- Hook 事件通过 `Session.send_event()` 发送到前端显示

### Hook 在 Agent 循环中的触发点

```text
Session.startup / resume / clear
  -> run_pending_session_start_hooks()
     -> 注入 additional_contexts 作为 DeveloperInstructions

用户输入处理
  -> inspect_pending_input()
     -> run_user_prompt_submit_hooks()
        -> 阻止: 丢弃用户输入
        -> 通过: 记录用户输入 + 注入上下文

工具执行前
  -> run_pre_tool_use_hooks()
     -> 阻止: 跳过工具执行，返回阻止原因
     -> 通过: 继续执行工具

工具执行后
  -> run_post_tool_use_hooks()
     -> 注入反馈到模型上下文
     -> 可以停止后续处理
```

### 事件流通信

Hook 的生命周期事件通过 `EventMsg` 协议发送到前端：

1. `HookStarted`：包含 `HookRunSummary`（预览信息）
2. `HookCompleted`：包含完整的执行结果（状态、输出条目、耗时）

前端通过这些事件展示 Hook 运行状态（如 "running post tool use hook"）。

### 上下文注入机制

Hook 的 `additional_context` 通过 `record_additional_contexts()` 注入到对话中，使用 `DeveloperInstructions` 类型。这意味着 Hook 上下文会被作为 developer 级别的指令注入，模型会将其视为系统级指导。

```rust
fn additional_context_messages(additional_contexts: Vec<String>) -> Vec<ResponseItem> {
    additional_contexts
        .into_iter()
        .map(|ctx| DeveloperInstructions::new(ctx).into())
        .collect()
}
```

### 权限模式映射

Hook 输入中的 `permission_mode` 字段根据 TurnContext 的审批策略映射：

```rust
fn hook_permission_mode(turn_context: &TurnContext) -> String {
    match turn_context.approval_policy.value() {
        AskForApproval::Never => "bypassPermissions",
        _ => "default",
    }
}
```

Hook 可以感知当前会话的权限模式，据此做出不同的策略决策。

## 与 Claude Code Hooks 的对比

### Hook 点差异

| 维度 | Claude Code | Codex CLI |
|------|------------|-----------|
| SessionStart | 支持 | 支持（含 Codex 扩展的 source 匹配） |
| PreToolUse | 支持 | 支持（仅 Bash 工具） |
| PostToolUse | 支持 | 支持（仅 Bash 工具） |
| UserPromptSubmit | 支持 | 支持 |
| Stop | 支持 | 支持（含 continuation prompt 机制） |
| Notification | 支持 | 通过 legacy_notify 兼容 |

### 执行模型差异

| 维度 | Claude Code | Codex CLI |
|------|------------|-----------|
| Handler 并行 | 串行 | 并行（join_all） |
| Handler 类型 | Command + Prompt + Agent | 仅 Command |
| PreToolUse approve | 支持 | 不支持（返回 Failed） |
| PreToolUse modify input | 支持 updatedInput | 不支持 |
| PostToolUse modify output | 支持 updatedMCPToolOutput | 不支持 |
| 超时默认值 | 600s | 600s（一致） |
| 退出码 2 语义 | 阻塞 | 阻塞（一致） |

### 配置方式差异

| 维度 | Claude Code | Codex CLI |
|------|------------|-----------|
| 配置文件 | hooks.json | hooks.json（格式兼容） |
| 配置位置 | settings.json 内联或单独文件 | ConfigLayer 层栈中的 hooks.json |
| turn_id 字段 | 无 | Codex 扩展字段 |
| tool_name | 支持所有工具 | 硬编码为 "Bash" |

### Codex 特有扩展

1. **turn_id**：Codex 在所有支持 turn 的 Hook 输入中额外暴露 `turn_id` 字段，让内部 Hook 消费者可以关联到具体的 turn。

2. **Stop Hook 的续行机制**：Stop hook 的 `decision: block` 会生成 `HookPromptFragment`，这些片段作为续行 prompt 注入，让 Agent 在"应该停止"时继续工作。

3. **Legacy Notify 兼容**：保留了旧的 notify hook 机制（fire-and-forget 的 argv 通知），通过 `after_agent` Hook 列表实现向后兼容。

## 设计精妙之处

### 1. 协议兼容 + 功能子集

Codex 的 Hooks 配置格式完全兼容 Claude Code 规范，但执行能力是严格子集。这意味着用户可以将 Claude Code 的 hooks.json 直接用于 Codex，不支持的特性会被优雅地跳过并生成 warning。这种"格式兼容 + 功能裁剪"的策略降低了迁移成本。

### 2. "守卫而非修改器"的安全哲学

PreToolUse Hook 可以阻止工具执行，但不能自动批准、不能修改输入。这种单向权限设计（只能说不，不能说是）确保了 Hook 系统不会成为权限绕过的通道。

### 3. 退出码 2 的快捷通道

无需构造复杂的 JSON 输出，简单脚本只需 `echo "reason" >&2 && exit 2` 即可实现阻塞。这降低了 Hook 的编写门槛，同时保持了协议的完整性。

### 4. 分层事件模块

每个 Hook 事件有独立的模块，包含自己的 Request/Outcome/解析逻辑。这种设计使得新增 Hook 事件类型时不需要修改已有代码，符合开闭原则。

### 5. OnceLock Schema 缓存

`schema_loader.rs` 使用 `OnceLock` 在首次访问时加载所有 JSON Schema，后续访问零开销。Schema 同时用于运行时验证（确保 Wire 格式稳定）和测试（通过 fixture 对比确保 Schema 不被意外修改）。

### 6. 纯文本上下文回退

SessionStart 和 UserPromptSubmit 的 Hook 输出如果不是 JSON，会被当作纯文本额外上下文注入给模型。这提供了最简单的上下文注入方式：Hook 脚本只需 `echo "Remember to check tests"` 即可向模型注入指令。但前提是输出不能以 `{` 或 `[` 开头，否则会被视为损坏的 JSON 而报错。
