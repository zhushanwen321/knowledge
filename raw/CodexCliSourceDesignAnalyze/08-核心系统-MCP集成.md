# 08 - 核心系统：MCP 集成

## 概述

Codex CLI 的 MCP（Model Context Protocol）集成是整个系统中代码量最大、复杂度最高的子系统之一。它同时承担两个角色：作为 **MCP Client** 连接外部 MCP Server 以扩展工具能力，作为 **MCP Server** 向外部宿主（IDE、其他 Agent）暴露 Codex 自身的能力。

整个 MCP 子系统分布在三个核心 crate 中：

| Crate | 代码量 | 职责 |
|-------|--------|------|
| `codex-mcp` | ~4,500 行 | 连接管理器、工具命名空间、配置快照 |
| `rmcp-client` | ~5,000 行 | MCP 客户端传输层、OAuth 认证、Elicitation 交互 |
| `mcp-server` | ~2,500 行 | MCP Server 模式，暴露 `codex` 和 `codex-reply` 工具 |

设计上的核心决策是：**基于官方 Rust MCP SDK `rmcp` 构建，而非自行实现协议**。这让 Codex 团队能将精力集中在连接管理、认证流程和工具映射等增值层。

## 1. MCP 连接管理器

源码路径：`codex-rs/codex-mcp/src/mcp_connection_manager.rs`

### 1.1 架构设计

`McpConnectionManager` 是整个 MCP 客户端侧的核心枢纽。它管理多个 MCP Server 连接，聚合所有 Server 的工具，并以统一的接口暴露给 Codex 核心层。

```text
McpConnectionManager
    |-- clients: HashMap<String, AsyncManagedClient>  // 每个 server 一个 client
    |-- server_origins: HashMap<String, String>        // server 来源信息
    |-- elicitation_requests: ElicitationRequestManager // 交互确认管理
```

关键设计决策：

**异步延迟初始化（Lazy Async Initialization）**。`AsyncManagedClient` 内部持有一个 `Shared<BoxFuture<...>>`，这是一个可以被多次 await 的共享 Future。这意味着所有 Server 的初始化可以并发启动，但调用方在需要时才等待结果。

```rust
// AsyncManagedClient 的核心结构
struct AsyncManagedClient {
    client: Shared<BoxFuture<'static, Result<ManagedClient, StartupOutcomeError>>>,
    startup_snapshot: Option<Vec<ToolInfo>>,  // 磁盘缓存快照，用于启动加速
    startup_complete: Arc<AtomicBool>,
    tool_plugin_provenance: Arc<ToolPluginProvenance>,
}
```

这个设计的精妙之处在于：`Shared` Future 是一种"一次执行、多次消费"的模式。无论有多少调用方同时请求同一个 Client，底层初始化逻辑只执行一次。

### 1.2 启动流程与并发模型

`McpConnectionManager::new()` 的启动流程如下：

1. 为每个配置的 MCP Server 创建 `AsyncManagedClient`（此时不阻塞）
2. 为每个 Server 在 `JoinSet` 中 spawn 一个监控任务
3. 立即返回 `(manager, cancel_token)` 对
4. 监控任务在后台等待各自 Server 的初始化完成，然后发射启动状态事件
5. 所有监控任务完成后，发送 `McpStartupComplete` 汇总事件

```text
时间线：
t0: 为 3 个 Server 创建 AsyncManagedClient（无阻塞）
t0: spawn 3 个监控任务 + 返回 manager
t1: Server A 初始化完成 -> emit McpStartupUpdate(Ready)
t2: Server C 初始化完成 -> emit McpStartupUpdate(Ready)
t5: Server B 超时 -> emit McpStartupUpdate(Failed)
t5: emit McpStartupComplete { ready: [A, C], failed: [B] }
```

这种"发射后不管（fire-and-forget）"的模式确保 Codex 主线程不会因为某个 MCP Server 启动慢而被阻塞。

### 1.3 Codex Apps 工具缓存

针对 `codex_apps`（ChatGPT 托管的 MCP 服务），系统引入了磁盘缓存机制来加速启动：

- 缓存路径：`$CODEX_HOME/cache/codex_apps_tools/{user_hash}.json`
- 缓存 key 基于用户认证信息（account_id + chatgpt_user_id）计算 SHA1
- 缓存包含 schema_version，用于版本兼容性检查
- 初始化期间，如果磁盘缓存命中，`startup_snapshot` 会立即返回缓存的工具列表
- 初始化完成后，实际工具列表替换缓存

这个设计的价值在于：当用户已登录 ChatGPT 且网络延迟较高时，Codex 可以用缓存的工具列表立即开始响应，而不必等待远程 MCP Server 返回。

### 1.4 Sandbox State 通知

`McpConnectionManager` 实现了一个自定义 MCP 扩展 `codex/sandbox-state/update`。当 Codex 的沙箱策略发生变化时，Manager 会向所有声明支持该能力的 MCP Server 推送通知：

```rust
pub const MCP_SANDBOX_STATE_CAPABILITY: &str = "codex/sandbox-state";
pub const MCP_SANDBOX_STATE_METHOD: &str = "codex/sandbox-state/update";
```

这允许 MCP Server 根据当前沙箱状态调整行为（例如，在只读模式下拒绝文件写入操作）。

## 2. MCP 客户端实现

源码路径：`codex-rs/rmcp-client/src/rmcp_client.rs`

### 2.1 传输层架构

`RmcpClient` 支持两种传输方式，对应 MCP 协议的两种传输配置：

| 传输方式 | 配置名称 | 实现方式 | 典型场景 |
|---------|---------|---------|---------|
| Stdio | `McpServerTransportConfig::Stdio` | 子进程 + stdin/stdout | 本地 MCP Server（如文件系统工具） |
| Streamable HTTP | `McpServerTransportConfig::StreamableHttp` | HTTP/POST + SSE 流 | 远程 MCP Server（如 GitHub Copilot） |

`RmcpClient` 的状态机模型：

```text
ClientState::Connecting { transport: Option<PendingTransport> }
    |-- initialize() -->
ClientState::Ready {
    _process_group_guard: Option<ProcessGroupGuard>,
    service: Arc<RunningService<RoleClient, ElicitationClientService>>,
    oauth: Option<OAuthPersistor>,
}
```

Connecting 状态持有尚未完成的传输层，Ready 状态持有已建立的连接服务。这种显式状态机确保了初始化只能执行一次。

### 2.2 Streamable HTTP 客户端

Codex 自行实现了 `StreamableHttpClient` trait，而不是使用 rmcp SDK 的默认实现。原因是可以精细控制 HTTP 请求头处理、认证注入和会话管理：

```rust
impl StreamableHttpClient for StreamableHttpResponseClient {
    async fn post_message(...) -> Result<StreamableHttpPostResponse> {
        // 1. 设置 Accept: text/event-stream, application/json
        // 2. 注入 Bearer token（如有）
        // 3. 注入 Mcp-Session-Id（如有）
        // 4. 处理 401 Unauthorized -> 触发 OAuth
        // 5. 处理 404 + session_id -> Session 过期
        // 6. 根据 Content-Type 分发：SSE 流 / JSON / 错误
    }
}
```

HTTP 通信使用 `Mcp-Session-Id` 头来维持会话。当服务端返回 404 时，客户端自动检测会话过期，触发重连。

### 2.3 会话恢复机制

`RmcpClient` 实现了透明的会话恢复。当检测到 HTTP 404（会话过期）时：

```rust
async fn run_service_operation<T, F, Fut>(&self, ...) -> Result<T> {
    match Self::run_service_operation_once(...).await {
        Ok(result) => Ok(result),
        Err(error) if Self::is_session_expired_404(&error) => {
            // 1. 获取 session_recovery_lock 防止并发恢复
            // 2. 双重检查：是否已有其他线程恢复
            // 3. 创建新的 transport
            // 4. 重新初始化连接
            self.reinitialize_after_session_expiry(&service).await?;
            // 5. 用新连接重试操作
            Self::run_service_operation_once(recovered_service, ...).await
        }
        Err(error) => Err(error.into()),
    }
}
```

关键设计细节：
- 使用 `session_recovery_lock: Mutex<()>` 防止并发恢复
- 双重检查模式（Double-Check Locking）：恢复前检查 `Arc::ptr_eq`，如果 service 指针已变，说明其他线程已完成恢复
- 恢复后自动持久化 OAuth token

### 2.4 子进程管理

对于 Stdio 传输，Codex 实现了完善的子进程生命周期管理：

- `kill_on_drop(true)`：RmcpClient 被 drop 时自动终止子进程
- Unix 上创建独立进程组（`process_group(0)`），防止子进程收到 Codex 自身的信号
- `ProcessGroupGuard`：Drop 时先发送 SIGTERM，2 秒后 escalate 为 SIGKILL
- stderr 被 pipe 出来并以 `info!` 级别记录，方便调试 MCP Server 问题

## 3. OAuth 认证流程

源码路径：`codex-rs/rmcp-client/src/oauth.rs`、`perform_oauth_login.rs`

### 3.1 双层凭证存储

OAuth 凭证存储支持三种模式：

| 模式 | 说明 | 存储位置 |
|------|------|---------|
| `Auto`（默认） | 优先系统 keyring，失败回退文件 | keyring -> 文件 |
| `Keyring` | 仅使用系统 keyring | macOS Keychain / Windows Credential Manager / Linux DBus Secret Service |
| `File` | 仅使用文件 | `$CODEX_HOME/.credentials.json` |

存储 key 的计算方式：`{server_name}|{sha256_prefix({type:"http", url:..., headers:{}})}`。使用 SHA256 截断前 16 位，既保持唯一性又避免暴露完整 URL。

文件存储在 Unix 上自动设置 0o600 权限（仅所有者可读写）。

### 3.2 OAuth 登录流程

`perform_oauth_login.rs` 实现了完整的 OAuth 2.0 Authorization Code Flow：

```text
1. 启动本地 HTTP 回调服务器（tiny_http）
   - 默认绑定 127.0.0.1:0（随机端口）
   - 可配置固定端口或自定义 callback URL

2. 使用 rmcp SDK 的 OAuthState 发起授权
   - 发现服务端的 OAuth metadata（.well-known/oauth-authorization-server）
   - 注册客户端（动态客户端注册）
   - 构建授权 URL + state 参数

3. 打开浏览器或打印 URL
   - 使用 webbrowser crate 自动打开
   - 失败时打印 URL 供用户手动复制

4. 等待回调
   - 本地服务器接收 ?code=xxx&state=yyy
   - 验证 CSRF state
   - 解析 authorization code

5. 用 code 换取 token
   - rmcp SDK 处理 token exchange
   - 自动计算 expires_at 时间戳

6. 持久化凭证
   - 按 store_mode 写入 keyring/文件
   - keyring 写入成功后清除文件副本
```

### 3.3 Token 自动刷新

`OAuthPersistor` 负责自动刷新和持久化 OAuth token：

- 每次服务操作前调用 `refresh_if_needed()`，检查 token 是否即将过期（提前 30 秒）
- 每次服务操作后调用 `persist_if_needed()`，如果 token 发生变化则写入存储
- 使用 `last_credentials` 缓存避免无谓的写入操作
- 如果 refresh token 失效，凭证会被清除

## 4. Elicitation 交互确认机制

源码路径：`codex-rs/codex-mcp/src/mcp_connection_manager.rs`（ElicitationRequestManager）、`codex-rs/rmcp-client/src/elicitation_client_service.rs`

### 4.1 Elicitation 协议

Elicitation 是 MCP 2025-06-18 规范引入的新特性，允许 MCP Server 向客户端发起交互请求（确认、表单填写等）。Codex 完整支持了两种 Elicitation：

- **Form Elicitation**：Server 发送 JSON Schema 描述的表单，用户填写后返回
- **URL Elicitation**：Server 发送一个 URL，引导用户到外部页面完成交互

### 4.2 确认策略

Elicitation 的处理受审批策略控制：

```rust
fn elicitation_is_rejected_by_policy(approval_policy: AskForApproval) -> bool {
    match approval_policy {
        AskForApproval::Never => true,           // 直接拒绝
        AskForApproval::OnFailure => false,       // 允许
        AskForApproval::OnRequest => false,       // 允许
        AskForApproval::UnlessTrusted => false,   // 允许
        AskForApproval::Granular(config) => !config.allows_mcp_elicitations(),
    }
}
```

在 `Never` 策略 + `DangerFullAccess`/`ExternalSandbox` 沙箱的组合下，空的 Form Elicitation 会自动批准（因为这只是简单的确认，不需要用户输入）。这避免了在全自动化模式下被无关紧要的确认打断。

### 4.3 事件流架构

Elicitation 请求通过 Codex 的事件系统流转：

```text
MCP Server -> RmcpClient (ElicitationClientService)
    -> ElicitationRequestManager.make_sender()
    -> tx_event.send(Event::ElicitationRequest)
    -> Codex 核心层（UI/REPL）
    -> 用户响应
    -> McpConnectionManager.resolve_elicitation()
    -> oneshot::Sender -> ElicitationRequestManager.resolve()
    -> 返回给 MCP Server
```

`ElicitationRequestManager` 维护一个 `ResponderMap`（HashMap），用 `(server_name, request_id)` 作为 key，每个请求对应一个 `oneshot::Sender`。当用户在 UI 中响应时，通过 `resolve()` 方法找到对应的 Sender 并发送结果。

## 5. 工具暴露与路由

### 5.1 工具命名空间设计

源码路径：`codex-rs/codex-mcp/src/mcp_tool_names.rs`

MCP 工具需要映射为 Responses API 兼容的函数调用名称。Responses API 要求工具名匹配 `^[a-zA-Z0-9_-]+$` 且长度不超过 64 字节。Codex 的命名方案：

```text
mcp__{server_name}__{tool_name}
```

当出现命名冲突时，系统通过追加 SHA1 hash 后缀来消歧：

```text
// 命名冲突消歧流程：
1. 原始名称 -> sanitize（非字母数字替换为 _）
2. 检查命名空间冲突 -> 追加 namespace hash
3. 检查工具名冲突 -> 追加 tool hash
4. 检查总长度 -> 截断 + 追加 hash
5. 极端情况 -> 循环递增 attempt 直到唯一
```

对于 `codex_apps` 的工具，命名有特殊处理：
- `callable_namespace` 会包含 connector_name（如果存在），形成 `mcp__codex_apps__{connector_name}__`
- `callable_name` 会去除 connector_name 前缀（因为已经在 namespace 中体现了）
- 工具的 title 也会去除 connector_name 前缀

### 5.2 工具 Schema 转换

MCP Server 返回的工具定义需要经过几层转换才能暴露给模型：

1. **文件参数掩码**：对于声明了 `openai/fileParams` meta 的工具，其对应参数的 schema 会被替换为字符串类型 + 文件路径提示。这确保模型知道应该传入本地文件路径而非文件内容。

2. **工具过滤**：`ToolFilter` 支持白名单（`enabled_tools`）和黑名单（`disabled_tools`）。白名单为空表示允许所有工具。

3. **Plugin 来源标注**：`ToolPluginProvenance` 为工具的 description 追加 plugin 来源信息，让模型知道该工具来自哪个插件。

4. **Connector ID 过滤**：`codex_apps` 的工具会根据 `is_connector_id_allowed` 过滤掉不允许的 connector。

### 5.3 工具调用路由

当模型调用一个 MCP 工具时：

```text
1. parse_tool_name("mcp__github__search_repo")
   -> list_all_tools() 查找
   -> 返回 (server_name: "github", tool_name: "search_repo")

2. call_tool("github", "search_repo", arguments)
   -> client_by_name("github") 获取 ManagedClient
   -> ToolFilter.allows("search_repo") 检查
   -> RmcpClient.call_tool("search_repo", arguments, meta, timeout)
   -> 结果转换为 CallToolResult
```

`parse_tool_name` 的实现值得注意：它先调用 `list_all_tools()` 获取完整的工具映射，然后从中查找。这意味着每次解析都需要访问工具列表。但因为 `AsyncManagedClient` 内部有缓存机制，这个开销是可控的。

## 6. MCP Server 模式

源码路径：`codex-rs/mcp-server/`

### 6.1 Server 架构

Codex 可以作为 MCP Server 运行，允许外部宿主（如 IDE、其他 AI Agent）通过 MCP 协议调用 Codex 的能力。Server 通过 stdio 通信，架构为经典的三任务模型：

```text
stdin_reader -> incoming_tx -> MessageProcessor -> outgoing_tx -> stdout_writer
```

- **stdin_reader**：逐行读取 JSON-RPC 消息，推送到 channel
- **MessageProcessor**：路由和处理所有 MCP 请求
- **stdout_writer**：将响应写回 stdout

### 6.2 暴露的工具

Server 暴露两个工具：

| 工具名 | 功能 | 参数 |
|--------|------|------|
| `codex` | 启动新的 Codex 会话 | prompt（必填）, model, profile, cwd, approval-policy, sandbox, config, base-instructions, developer-instructions, compact-prompt |
| `codex-reply` | 继续已有的 Codex 会话 | threadId（或 deprecated 的 conversationId）, prompt（必填） |

工具的 JSON Schema 通过 `schemars` crate 从 Rust 结构体自动生成，确保 Schema 始终与代码同步。

### 6.3 会话执行模型

`codex` 工具调用的执行流程：

1. 解析参数为 `CodexToolCallParam`
2. 通过 `CodexToolCallParam::into_config()` 构建 `Config`（支持完整的配置覆盖）
3. 通过 `ThreadManager::start_thread()` 启动新的 Codex 会话
4. 提交初始 prompt
5. 进入事件循环 `run_codex_tool_session_inner()`

在事件循环中，Codex 事件被转换为 MCP 通知发送给客户端。特殊的交互事件（exec approval、patch approval）通过 Elicitation 机制转发给宿主处理。当 `TurnComplete` 事件到达时，最终结果作为 `tools/call` 响应返回。

### 6.4 与 CLI/IDE 集成

Server 模式的设计目标是让 Codex 成为可嵌入的 Agent 引擎：

- 通过 stdio 通信，任何支持 MCP 的宿主都可以直接集成
- 支持 `tools/list_changed` 通知，未来可以动态更新工具列表
- 通过 `codex-reply` 支持多轮对话，宿主可以在任意时刻继续对话
- 审批事件通过 Elicitation 转发，宿主可以实现自己的审批 UI

## 7. 与 Claude Code MCP 系统的对比

### 7.1 客户端实现差异

| 维度 | Codex CLI | Claude Code |
|------|-----------|-------------|
| SDK 选择 | 官方 rmcp Rust SDK | 自研 TypeScript MCP SDK |
| 传输支持 | Stdio + Streamable HTTP | Stdio + SSE |
| 连接管理 | `Shared<Future>` + 异步初始化 | 同步初始化 + 连接池 |
| 会话恢复 | 透明自动恢复（404 检测） | 无内置恢复 |
| 缓存 | 磁盘缓存（codex_apps 专用） | 无缓存层 |

Codex 的 Streamable HTTP 支持比 Claude Code 的 SSE 更符合 MCP 协议的最新演进方向。Streamable HTTP 在保持 SSE 推送能力的同时，提供了更好的请求-响应语义。

### 7.2 认证流程差异

| 维度 | Codex CLI | Claude Code |
|------|-----------|-------------|
| OAuth 流程 | 完整实现（Dynamic Registration + Authorization Code） | 基础 OAuth + 手动 token 配置 |
| Token 存储 | 系统 keyring + 文件回退 | 文件存储 |
| Token 刷新 | 自动刷新（提前 30 秒） | 手动刷新 |
| 内置认证 | ChatGPT token 注入（codex_apps） | 无内置集成 |

Codex 的 OAuth 实现更为完善，特别是 Dynamic Client Registration 和自动 token 刷新。这是因为 Codex 需要与 ChatGPT 的 App 生态集成，认证是核心需求。

### 7.3 工具路由差异

| 维度 | Codex CLI | Claude Code |
|------|-----------|-------------|
| 命名格式 | `mcp__{server}__{tool}`（双下划线分隔） | `mcp__{server}__{tool}`（双下划线分隔） |
| 冲突消歧 | SHA1 hash 后缀 + 循环重试 | 无显式消歧机制 |
| Schema 转换 | 文件参数掩码 + Plugin 来源标注 | 基本透传 |
| 过滤 | 白名单 + 黑名单 | 无过滤 |

两者在命名格式上高度一致，但 Codex 的冲突消歧机制更健壮。

### 7.4 Elicitation 支持

| 维度 | Codex CLI | Claude Code |
|------|-----------|-------------|
| Form Elicitation | 完整支持 | 不支持 |
| URL Elicitation | 完整支持 | 不支持 |
| 自动批准 | 策略驱动的自动批准 | N/A |
| Server 模式 | 通过 Elicitation 转发审批 | N/A |

Codex 是目前少数完整实现 MCP Elicitation 规范的客户端之一。这个功能在 MCP Server 模式下尤其重要，因为它允许 Codex 将自身的审批请求（执行命令、文件修改）转发给宿主应用。

## 8. 设计精妙之处总结

1. **Shared Future 模式**：用 `futures::Shared` 实现了一次初始化、多次消费，避免了并发初始化问题，同时不阻塞调用方。

2. **启动快照缓存**：通过磁盘缓存实现了"先展示、后验证"的快速启动体验，这是大规模 MCP 工具集场景下的必要优化。

3. **双重检查的会话恢复**：`session_recovery_lock` + `Arc::ptr_eq` 的组合既防止了并发恢复，又避免了重复恢复。这种模式在分布式系统中很常见，但在 MCP 客户端中很少见。

4. **ProcessGroupGuard**：Drop 时从 SIGTERM 升级到 SIGKILL 的渐进式清理策略，确保 MCP 子进程不会成为僵尸进程。独立进程组的创建则避免了信号传播问题。

5. **工具命名的冲突消歧**：多级 hash + 截断 + 循环重试的组合，确保在任何命名冲突场景下都能生成合法且唯一的工具名称。这是一个典型的"看似简单实则复杂"的工程问题。

6. **Elicitation 双向桥接**：Codex 既能作为 MCP Client 接收 Server 的 Elicitation 请求，又能作为 MCP Server 将自身的审批请求以 Elicitation 形式发出。这种双向能力使得 Codex 可以作为 Agent 链中的中间节点。
