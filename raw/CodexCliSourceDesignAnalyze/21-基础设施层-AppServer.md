# 基础设施层 - AppServer

App Server 是 Codex CLI 的核心服务端组件，承载所有业务逻辑的请求处理、会话管理和事件分发。它不是传统意义上的 Web 服务器，而是一个面向编辑器集成（VSCode 插件等）和本地 CLI 的 JSON-RPC 服务中枢。

## 模块概览

| 模块 | 路径 | 行数 | 职责 |
|------|------|------|------|
| app-server | `codex-rs/app-server/` | ~23,000 | 核心 Server，消息处理、线程管理 |
| app-server-client | `codex-rs/app-server-client/` | ~3,000 | 嵌入式客户端封装 |
| exec-server | `codex-rs/exec-server/` | ~4,200 | 命令执行服务器 |

源码路径（除非特别标注，均相对于 `codex-rs/`）：
- `app-server/src/lib.rs` - 入口和主循环
- `app-server/src/codex_message_processor.rs` - 10K 行消息处理器
- `app-server/src/in_process.rs` - 嵌入式运行时
- `app-server/src/transport/` - 传输层实现

---

## 一、App Server 架构

### 1.1 两种运行模式

App Server 支持两种运行模式，共享同一套 `MessageProcessor` 内核，仅在传输层和生命周期管理上有差异。

**独立进程模式**（`main.rs`）

通过命令行启动为独立进程，监听 stdio 或 WebSocket：

```text
codex-app-server --listen stdio://
codex-app-server --listen ws://127.0.0.1:8080
```

入口函数 `run_main_with_transport()` 负责：
1. 解析配置（ConfigBuilder）和云需求（CloudRequirementsLoader）
2. 初始化遥测（OpenTelemetry）
3. 根据传输类型启动对应的连接器
4. 启动处理器循环和出站路由循环
5. 等待关闭信号，graceful drain

**嵌入式模式**（`in_process.rs`）

在 CLI 进程内部直接运行，用内存通道替代网络传输：

```text
InProcessStartArgs -> start() -> InProcessClientHandle
```

TUI 和 exec 表面通过 `codex-app-server-client` crate 调用此模式。所有请求仍然走 JSON-RPC 协议序列化/反序列化路径，保持行为一致性。

### 1.2 为什么保留 JSON-RPC 协议

嵌入式模式下数据不经过网络，但仍然使用完整的 JSON-RPC 序列化。这个设计决策的原因：
- `MessageProcessor` 内部的所有 handler 都假设输入输出是 JSON-RPC 格式
- 避免维护两条执行路径，减少行为分叉
- 测试可以直接复用，因为协议语义完全一致
- 未来切换到远程模式无需改动上层调用方

### 1.3 Server 生命周期

```text
启动
 |
 |-- 解析配置 + 加载云需求
 |-- 初始化遥测/tracing
 |-- 创建传输层 (stdio/websocket/off)
 |-- 创建 EnvironmentManager (exec-server)
 |
 +-- 启动三个并发任务:
     |
     |-- [传输层任务] acceptor -> 接收连接 -> 投递 TransportEvent
     |
     |-- [出站路由任务] 接收 OutgoingEnvelope -> 路由到各连接的 writer
     |
     |-- [处理器任务] 接收 TransportEvent -> 分发给 MessageProcessor
                    -> 监听 thread_created 广播
                    -> 处理关闭信号
```

关键通道设计：
- `transport_event_tx/rx` - 传输层到处理器的入站事件
- `outgoing_tx/rx` - 处理器到出站路由的出站消息
- `outbound_control_tx/rx` - 处理器到出站路由的连接生命周期控制

三个通道各有专属的 tokio task，互不阻塞。处理器不需要关心传输层 IO，出站路由不需要关心业务逻辑。

---

## 二、传输层设计

传输层定义在 `app-server/src/transport/mod.rs`，支持三种传输方式：

### 2.1 AppServerTransport 枚举

```rust
pub enum AppServerTransport {
    Stdio,                           // 单客户端，进程生命周期绑定
    WebSocket { bind_address: SocketAddr },  // 多客户端
    Off,                             // 禁用直接传输（仅 remote-control）
}
```

### 2.2 Stdio 传输（`transport/stdio.rs`）

专为 VSCode 插件等嵌入式场景设计：
- 单连接模式，stdin 逐行读取 JSON-RPC 消息
- 从 `initialize` 请求中提取客户端名称
- 连接断开时服务端自动退出（`shutdown_when_no_connections = true`）
- 不支持 graceful restart

设计考量：VSCode 插件作为宿主，通过 stdin/stdout 管道与 App Server 通信。插件关闭时管道关闭，Server 感知后自动退出。这避免了僵尸进程问题。

### 2.3 WebSocket 传输（`transport/websocket.rs`）

面向多客户端场景：
- 支持 graceful restart（SIGTERM/SIGINT 触发 drain）
- 第一次信号等待所有 assistant turn 完成
- 第二次信号强制断开
- 每个连接有独立的 `CancellationToken` 用于断连
- 支持认证策略（`transport/auth.rs`）

### 2.4 连接管理

每个连接维护三层状态：
1. **TransportEvent** - 传输层的连接打开/关闭/消息事件
2. **ConnectionState** - 处理器侧的会话状态（initialized、experimental_api 等）
3. **OutboundConnectionState** - 出站路由侧的写入器和过滤配置

三层状态通过 `Arc<AtomicBool>` 和 `Arc<RwLock<HashSet>>` 共享关键字段，避免跨 task 传递可变引用。

### 2.5 背压与过载保护

传输层实现了多层背压机制：

| 层级 | 策略 | 行为 |
|------|------|------|
| 入站请求 | `try_send` + overload error | 队列满时立即返回 -32929 错误码 |
| 入站响应/通知 | 阻塞 `send` | 等待队列有空间 |
| 出站广播 | `try_send` + 断连 | 慢客户端直接踢掉 |
| 出站定向（stdio）| 阻塞 `send` | 等待写入完成 |

这种差异化处理的原因：请求可以重试，所以返回错误码；响应丢失无法恢复，所以阻塞等待；慢的 WebSocket 客户端不应阻塞其他客户端，所以直接断开。

---

## 三、消息处理器架构

### 3.1 两级分发结构

消息处理分为两层：

```text
MessageProcessor（message_processor.rs, 1128行）
 |-- 处理 Initialize 握手
 |-- 处理配置类请求（ConfigRead/Write、FsRead/Write、FsWatch）
 |-- 处理外部 Agent 配置（ExternalAgentConfigDetect/Import）
 |
 +-- 委托给 CodexMessageProcessor:
     |-- 所有 Thread/Turn 操作
     |-- 认证操作（Login/Logout）
     |-- MCP 操作
     |-- 插件操作
     |-- Review、Audio 等高级功能
```

为什么分两层？`MessageProcessor` 处理的是"不需要会话上下文"的基础设施请求，而 `CodexMessageProcessor` 处理的都涉及 `ThreadManager` 和线程状态。分层让 `CodexMessageProcessor` 不需要关心 initialize 协议和传输层状态。

### 3.2 CodexMessageProcessor 的 10K 行结构

`codex_message_processor.rs` 是整个 App Server 最大的文件，核心结构：

```rust
pub(crate) struct CodexMessageProcessor {
    auth_manager: Arc<AuthManager>,
    thread_manager: Arc<ThreadManager>,
    outgoing: Arc<OutgoingMessageSender>,
    analytics_events_client: AnalyticsEventsClient,
    config: Arc<Config>,
    cli_overrides: Arc<RwLock<Vec<(String, TomlValue)>>>,
    runtime_feature_enablement: Arc<RwLock<BTreeMap<String, bool>>>,
    cloud_requirements: Arc<RwLock<CloudRequirementsLoader>>,
    active_login: Arc<Mutex<Option<ActiveLogin>>>,
    pending_thread_unloads: Arc<Mutex<HashSet<ThreadId>>>,
    thread_state_manager: ThreadStateManager,
    thread_watch_manager: ThreadWatchManager,
    command_exec_manager: CommandExecManager,
    pending_fuzzy_searches: Arc<Mutex<...>>,
    fuzzy_search_sessions: Arc<Mutex<...>>,
    background_tasks: TaskTracker,
    feedback: CodexFeedback,
    log_db: Option<LogDbLayer>,
}
```

请求分发的 `process_request` 方法是一个巨型 `match`，覆盖约 60 种 `ClientRequest` 变体。每个变体调用独立的 handler 方法，handler 方法的命名与请求类型一一对应（如 `ThreadStart` -> `thread_start()`）。

### 3.3 请求处理的核心流程

以 `ThreadStart` 为例的完整链路：

```text
Client 发送 JSON-RPC request
    |
    v
传输层反序列化为 JSONRPCMessage::Request
    |
    v
MessageProcessor::process_request() 反序列化为 ClientRequest
    |
    v
MessageProcessor::handle_client_request() match 分发
    |
    v
CodexMessageProcessor::process_request() match 分发到 thread_start()
    |
    v
thread_start():
    1. 加载最新配置
    2. 构造 ConversationStartParams
    3. ThreadManager::start_conversation()
    4. 构造 ThreadStartResponse
    5. 通过 outgoing 发送 response
    6. 启动 thread listener 监听事件
```

### 3.4 线程状态管理（`thread_state.rs`）

`ThreadStateManager` 管理所有活跃线程的订阅关系：

- 每个 thread 有一个 `ThreadState`，包含 listener、pending interrupt、turn summary 等
- 每个 connection 可以订阅多个 thread
- 每个 thread 可以被多个 connection 订阅
- 连接关闭时自动清理所有订阅

`listener_generation` 机制确保旧 listener 不会收到新事件，避免事件串流。当 thread 的 listener 更换时，generation 递增，旧 listener 自动失效。

### 3.5 线程监听器与事件流

当 connection 订阅某个 thread 后，`CodexMessageProcessor` 会启动一个 listener task：

1. 通过 `CodexThread::subscribe()` 获取事件流
2. 将 core 层的 `EventMsg` 转换为 app-server 协议的 `ServerNotification`
3. 通过 `ThreadScopedOutgoingMessageSender` 发送到订阅的 connections
4. 处理 turn 完成时的状态转换和清理

这个 listener task 是事件从 core 层流向客户端的核心通道。

---

## 四、出站消息系统（`outgoing_message.rs`）

### 4.1 OutgoingMessageSender

所有从 Server 到 Client 的消息都通过 `OutgoingMessageSender` 发送。它管理：
- 请求上下文（用于 tracing 传播）
- 服务端请求的回调（用于接收客户端响应）
- 消息路由（定向发送 vs 广播）

### 4.2 ThreadScopedOutgoingMessageSender

为特定 thread + connection 组合创建的发送器。关键功能：
- `send_request()` - 发送需要客户端响应的请求（如审批）
- `abort_pending_server_requests()` - turn 结束时取消所有未完成的审批请求

这解决了"turn 中途被 interrupt 时，未处理的审批请求怎么办"的问题 -- 全部以错误响应取消。

### 4.3 消息过滤

出站消息在路由时会根据连接能力进行过滤：
- 未启用 experimental API 的客户端不会收到 experimental 字段
- 订阅了 opt-out 的客户端会跳过特定通知类型
- 未初始化的连接不会收到广播消息

---

## 五、App Server Client

### 5.1 双模式客户端

`codex-app-server-client` crate 提供两种客户端：

**InProcess 客户端**（`lib.rs`）
- 包装 `in_process::InProcessClientHandle`
- 通过 worker task 桥接调用方和 runtime
- 有界队列，背压表现为 `WouldBlock` 错误
- 保证关键事件（TurnCompleted、ItemCompleted 等）不丢失

**Remote 客户端**（`remote.rs`）
- 通过 WebSocket 连接到远程 App Server
- 使用 JSON-RPC over WebSocket 协议
- 支持重连和认证

### 5.2 事件投递保证

客户端将通知分为两个等级：
- **必须投递**（lossless）：TurnCompleted、ItemCompleted、AgentMessageDelta 等
- **尽力投递**（best-effort）：CommandExecutionOutputDelta、progress 等

必须投递的事件使用阻塞 `send`，宁可等待也不丢失。尽力投递的事件使用 `try_send`，队列满时直接丢弃。

这个分类是合理的：丢失流式文本的一部分会导致 TUI 显示永久性损坏，而丢失命令输出的一部分只是暂时性的显示延迟。

---

## 六、Exec Server

### 6.1 架构定位

Exec Server 提供命令执行和文件系统操作的抽象层，使 App Server 可以在本地或远程执行命令。

```text
App Server
    |
    v
EnvironmentManager
    |
    +-- [本地模式] LocalProcess + LocalFileSystem
    |
    +-- [远程模式] RemoteProcess + RemoteFileSystem
                        |
                        v
                    Exec Server (WebSocket)
```

### 6.2 EnvironmentManager

`exec-server/src/environment.rs` 的 `EnvironmentManager` 是核心入口：
- 通过 `CODEX_EXEC_SERVER_URL` 环境变量决定模式
- `OnceCell` 缓存确保会话期间环境不变
- 支持 `none` 值显式禁用执行能力

```rust
pub struct Environment {
    exec_server_url: Option<String>,
    remote_exec_server_client: Option<ExecServerClient>,
    exec_backend: Arc<dyn ExecBackend>,
}
```

`ExecBackend` trait 抽象了进程启动/写入/终止操作。`LocalProcess` 和 `RemoteProcess` 分别实现本地和远程执行。

### 6.3 RPC 框架

Exec Server 内部实现了轻量级 JSON-RPC 框架（`rpc.rs`）：
- `RpcRouter<S>` - 泛型路由器，通过 method name 分发到 handler
- `RpcClient` - 客户端，管理 pending request 和响应匹配
- 支持乱序响应匹配（通过 request ID）

与 App Server 的 RPC 框架独立实现，因为两者的使用模式不同：Exec Server 是简单的请求-响应模式，而 App Server 需要支持双向请求（Server Request）和通知。

### 6.4 文件系统抽象

`ExecutorFileSystem` trait 定义了文件操作接口：
- `read_file` / `write_file` / `create_directory`
- `get_metadata` / `read_directory` / `remove` / `copy`

本地实现直接调用 std::fs，远程实现通过 JSON-RPC 转发到 Exec Server。

---

## 七、与 Claude Code Bridge 系统的对比

| 维度 | Codex App Server | Claude Code Bridge |
|------|------------------|-------------------|
| 通信协议 | JSON-RPC 2.0 | 自定义 JSON over stdio |
| 连接模型 | 一对多（WebSocket）或一对一（stdio） | 一对一（stdio） |
| 消息方向 | 双向请求（Client/Server 都可以发起） | 单向请求 + 事件推送 |
| 序列化 | serde_json 全量序列化 | serde_json 全量序列化 |
| 传输层 | 可插拔（stdio/websocket/in-process） | 仅 stdio |
| 认证 | 支持 WebSocket 认证策略 | 无 |
| 关闭策略 | graceful drain（等待 turn 完成） | 进程退出即关闭 |

关键差异在于 App Server 的"双向请求"模型。Server 可以主动向 Client 发起请求（如审批命令执行），Client 必须响应。这使得 App Server 可以将权限决策推给客户端，而 Bridge 系统的权限决策通常在服务端内部完成。

### 设计取舍分析

**App Server 的双向请求模型** 的好处是客户端可以完全控制权限策略，代价是协议复杂度显著增加（需要管理 pending server request、超时、取消等）。

**Bridge 的单向模型** 更简单，但牺牲了灵活性 -- 宿主进程只能接收事件，无法参与决策。

App Server 选择复杂度的原因是它的目标场景（VSCode 插件）需要 UI 交互来处理审批。一个命令是否被允许执行，应该由用户在编辑器中点击"允许"或"拒绝"来决定，而不是由服务端自动判断。

---

## 八、关键设计模式

### 8.1 分层隔离

```text
传输层 (transport/)     -- 负责 IO 和连接管理
     |
处理器层 (message_processor + codex_message_processor)  -- 负责业务逻辑
     |
核心层 (codex-core)     -- 负责 LLM 交互和会话管理
```

每一层只依赖下一层的抽象接口，不跨层依赖。传输层不知道 thread 的存在，核心层不知道 JSON-RPC 的存在。

### 8.2 状态分片

App Server 的状态分散在多个组件中，而不是集中在一个"全局状态"结构里：
- 连接状态在 `lib.rs` 的 processor task 里
- 线程状态在 `ThreadStateManager` 里
- 认证状态在 `AuthManager` 里
- 配置状态在 `ConfigApi` 里

这种分散让每个组件可以独立加锁，减少锁竞争。但也增加了理解成本 -- 想要理解"一个连接关闭时发生了什么"，需要追踪多个组件的清理逻辑。

### 8.3 广播与定向分离

`OutgoingEnvelope` 枚举明确区分广播和定向消息：
- 广播（`Broadcast`）：发送给所有已初始化的连接
- 定向（`ToConnection`）：发送给特定连接

广播路径使用 `try_send`，不因慢客户端而阻塞。定向路径根据传输类型选择阻塞或非阻塞。这个设计保证了广播的吞吐量不受单个慢客户端影响。

---

## 九、Bespoke Event Handling（事件翻译层）

`bespoke_event_handling.rs`（4542 行）是 codex_message_processor 的子模块，负责将 core 层的 `EventMsg` 翻译为 app-server 协议的 `ServerNotification`。它是事件从 LLM 交互层流向客户端的关键桥梁。

### 9.1 事件翻译的核心挑战

Core 层的事件模型和 app-server 协议的模型并不完全对齐：
- Core 层的事件是面向内部的，包含原始的 rollout 数据、沙箱细节等
- App-server 协议的事件是面向客户端的，需要结构化的 UI 友好格式

`apply_bespoke_event_handling()` 函数接收一个 `EventMsg`，根据其类型执行不同的翻译逻辑，输出 `ServerNotification`。

### 9.2 审批请求的翻译

审批（approval）是最复杂的事件类型之一。当 core 层请求执行命令时：
1. `EventMsg::ExecApprovalRequest` 到达
2. 翻译为 `ServerRequestPayload::CommandExecutionRequestApproval`
3. 发送给客户端等待用户决策
4. 客户端返回决策后，翻译回 core 层的审批响应

这个过程中需要处理的细节包括：
- 将 core 层的沙箱权限模型翻译为 app-server 的 `AdditionalPermissionProfile`
- 处理 `execpolicy` 修正提案的翻译
- 处理网络策略修正的翻译

### 9.3 文件变更事件

文件变更的翻译涉及增量输出和最终审批两个阶段：
- `FileChangeOutputDelta` - 流式输出文件变更的 diff
- `FileChangeRequestApproval` - 请求用户批准文件写入

翻译时需要将 core 层的 patch 格式转换为 app-server 协议的结构化变更列表（`FileUpdateChange`）。

### 9.4 Hook 生命周期事件

Hook 的翻译相对简单，主要是透传：
- `HookStarted` -> 通知客户端 hook 开始执行
- `HookCompleted` -> 通知客户端 hook 完成

`maybe_emit_hook_prompt_item_completed()` 是一个特殊处理：将 hook 的 prompt 消息作为 ItemCompleted 事件发送，让客户端可以在 UI 中显示 hook 的执行进度。

---

## 十、Thread Watch 与状态追踪

`thread_status.rs`（813 行）实现了 `ThreadWatchManager`，负责追踪所有 thread 的运行时状态并广播状态变化。

### 10.1 ThreadWatchManager 的职责

- 追踪每个 thread 的运行状态（idle、running、error）
- 追踪 pending 的权限请求和用户输入请求数量
- 维护全局 running turn 计数（用于 graceful shutdown）
- 当状态变化时广播 `ThreadStatusChanged` 通知

### 10.2 Running Turn 计数

`running_turn_count_tx` 是一个 `watch::Sender<usize>`，用于广播当前正在运行的 assistant turn 数量。这个值被两个地方消费：
1. 主循环中的 shutdown 逻辑 -- 等待所有 turn 完成后再关闭
2. CLI 的 graceful restart 机制

### 10.3 ThreadWatchActiveGuard

当 thread 有 pending 的权限请求或用户输入请求时，`ThreadWatchActiveGuard` 会追踪这个状态。当 guard 被 drop 时（请求被响应或取消），自动更新 pending 计数。

这个 RAII 模式确保了即使请求处理过程中发生 panic，pending 计数也能正确递减。

---

## 十一、Command Exec 系统

`command_exec.rs`（1023 行）实现了 `CommandExecManager`，管理 App Server 侧的命令执行会话。

### 11.1 与 Exec Server 的关系

Command Exec 系统和 Exec Server 是两个不同的层次：
- **Exec Server**（`codex-rs/exec-server/`）提供底层的进程管理能力
- **Command Exec Manager**（`app-server/src/command_exec.rs`）在 App Server 内部管理命令执行会话

App Server 通过 `ExecBackend` trait 调用 Exec Server（本地或远程），然后通过 `CommandExecManager` 管理这些执行的会话生命周期。

### 11.2 会话管理

每个命令执行会话包含：
- `control_tx` - 控制通道（写入 stdin、resize、terminate）
- `SpawnedProcess` - 进程句柄

会话通过 `ConnectionProcessId`（connection_id + process_id）索引，确保不同连接的进程隔离。

### 11.3 输出流式传输

命令的 stdout/stderr 输出通过 `mpsc` 通道流式传输到客户端：
- 输出分块为 64KB 大小
- 通过 `CommandExecOutputDeltaNotification` 发送
- 支持 stdout 和 stderr 分开的流
- 有 output_bytes_cap 限制，防止无限输出

超时处理：命令执行有默认超时（`DEFAULT_EXEC_COMMAND_TIMEOUT_MS`），超时后进程被终止，返回退出码 124。还有 IO drain 超时，确保进程退出后的残留输出被读取。

---

## 十二、认证流程集成

### 12.1 ActiveLogin 状态机

`CodexMessageProcessor` 中的 `active_login` 字段管理认证流程的状态：

```text
None -> ActiveLogin::Browser { shutdown_handle, login_id }
     -> ActiveLogin::DeviceCode { cancel, login_id }
     -> None (认证完成或取消)
```

认证是互斥的 -- 同一时间只能有一个活跃的登录流程。新的登录请求会取消旧的。

### 12.2 ExternalAuth 桥接

`ExternalAuthRefreshBridge`（在 `message_processor.rs` 中）将 core 层的 auth refresh 请求翻译为 app-server 的 `ServerRequest::ChatgptAuthTokensRefresh`。这使得 core 层的 token 刷新可以通过客户端 UI 完成（例如弹出浏览器让用户重新登录）。

超时时间为 10 秒，超时后请求被取消并返回错误。这避免了 auth refresh 无限阻塞 LLM 请求。

### 12.3 多种认证方式

`login_v2()` 方法根据参数类型分发到不同的认证流程：
- `ApiKey` - 直接使用 API key
- `Chatgpt` - 浏览器登录
- `ChatgptDeviceCode` - 设备码登录
- `ChatgptAuthTokens` - 直接使用 ChatGPT token

每种方式有独立的生命周期管理，但共享 `active_login` 互斥状态。

---

## 十三、Graceful Shutdown 的设计精妙之处

### 13.1 三层关闭协调

App Server 的关闭需要协调三层：
1. 传输层停止接受新连接
2. 处理器等待所有 running turn 完成
3. 出站路由断开所有连接

通过 `ShutdownState` 结构体管理：
- 第一次信号：`requested = true`，开始 drain
- 第二次信号：`forced = true`，强制关闭
- `running_turn_count` 通过 `watch` channel 实时获取

### 13.2 Stdio vs WebSocket 的关闭策略差异

Stdio 模式：连接断开即关闭（`shutdown_when_no_connections = true`），因为没有其他客户端需要服务。

WebSocket 模式：支持 graceful restart，等待所有 turn 完成后再关闭。这是为了支持"服务端热更新"场景 -- 新版本的 App Server 启动后，旧版本优雅退出。

### 13.3 清理顺序

关闭时的清理顺序严格保证：
1. 停止接受新连接（`transport_shutdown_token.cancel()`）
2. 断开所有出站连接（`OutboundControlEvent::DisconnectAll`）
3. Drain background tasks
4. Shutdown threads（关闭所有 CodexThread）
5. 等待 transport accept handles 完成
6. 关闭遥测

这个顺序确保了：不再处理新请求 -> 通知客户端断开 -> 完成后台工作 -> 清理线程 -> 最终关闭。每一步都依赖前一步的完成。
