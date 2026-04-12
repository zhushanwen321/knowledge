---
title: Codex CLI 核心系统 - Agent循环引擎
type: source
tags: [AI Agent, Rust, 循环引擎, 设计模式, OpenAI]
created: 2026-04-11
updated: 2026-04-11
sources: [raw/CodexCliSourceDesignAnalyze/]
related: [[Codex CLI 整体架构设计]], [[Claude Code Agent循环系统]]
confidence: high
---

# Codex CLI 核心系统 - Agent循环引擎深度分析

## 1. 核心抽象：双队列模型

Codex CLI 的 Agent 循环建立在一个优雅的双队列（Queue Pair）模型之上。这个设计在 `core/src/codex.rs` 中实现。

### 1.1 Codex Struct 定义

```rust
// core/src/codex.rs:399-408
pub struct Codex {
    pub(crate) tx_sub: Sender<Submission>,       // Submission Queue - 用户输入
    pub(crate) rx_event: Receiver<Event>,         // Event Queue - Agent输出
    pub(crate) agent_status: watch::Receiver<AgentStatus>,
    pub(crate) session: Arc<Session>,
    pub(crate) session_loop_termination: SessionLoopTermination,
}
```

这是一个典型的 CSP（Communicating Sequential Processes）模型。`tx_sub` 是 Submission 的发送端，`rx_event` 是 Event 的接收端。外部调用者通过 `submit()` 发送操作请求，通过 `next_event()` 接收事件响应。

**设计意图**：将输入和输出解耦为两条独立通道。这不同于 Claude Code 的同步函数调用模式，Codex 选择了全异步的消息传递。好处是天然的背压控制（bounded channel 容量 512）和更好的并发安全性。

### 1.2 Submission 数据模型

Submission 定义在 `protocol/src/protocol.rs:108-116`：

```rust
pub struct Submission {
    pub id: String,              // UUID v7，用于关联 Event
    pub op: Op,                  // 操作类型
    pub trace: Option<W3cTraceContext>,  // 分布式追踪
}
```

核心操作类型 `Op` 是一个 30+ 变体的 tagged union，按职责可分为以下几类：

**用户交互类**：
- `UserInput` -- 旧式用户输入（仅含 items 和 schema）
- `UserTurn` -- 新式用户输入（含完整 turn 上下文：cwd、sandbox、model 等）
- `Interrupt` -- 中断当前任务
- `SteerInput` -- 在运行中的 turn 内追加输入

**审批响应类**：
- `ExecApproval` -- 批准/拒绝命令执行
- `PatchApproval` -- 批准/拒绝代码补丁
- `ResolveElicitation` -- 响应 MCP 服务器询问
- `UserInputAnswer` -- 响应用户输入请求
- `RequestPermissionsResponse` -- 响应权限请求

**会话管理类**：
- `Shutdown` -- 关闭会话
- `OverrideTurnContext` -- 更新 turn 级别的配置
- `Compact` / `Undo` / `ThreadRollback` -- 上下文管理
- `SetThreadName` -- 设置线程名称

**Agent间通信类**：
- `InterAgentCommunication` -- 多 Agent 间的消息传递

**实时对话类**：
- `RealtimeConversationStart/Audio/Text/Close` -- 语音/文本实时对话

`UserInput` 和 `UserTurn` 的分离值得注意。`UserTurn` 是后续增加的更完整的版本，每次提交都携带完整的上下文信息（cwd、sandbox policy、model 等），而 `UserInput` 依赖会话级别的持久上下文。这个演进反映了一个设计教训：**per-turn context 比 session-level context 更可靠**，因为每次提交都是自包含的。

### 1.3 Event 数据模型

Event 定义在 `protocol/src/protocol.rs:1352-1358`：

```rust
pub struct Event {
    pub id: String,      // 关联的 Submission id
    pub msg: EventMsg,   // 事件负载
}
```

`EventMsg` 是一个 50+ 变体的枚举，按生命周期阶段分为：

**Turn 生命周期**：
- `TurnStarted` / `TurnComplete` / `TurnAborted` -- turn 的开始、完成、中断

**模型输出流**：
- `AgentMessage` / `AgentMessageDelta` -- 文本输出及增量
- `AgentReasoning` / `AgentReasoningDelta` -- 推理过程及增量
- `RawResponseItem` -- 原始 API 响应项

**工具执行**：
- `ExecCommandBegin` / `ExecCommandOutputDelta` / `ExecCommandEnd` -- 命令执行
- `PatchApplyBegin` / `PatchApplyEnd` -- 补丁应用
- `McpToolCallBegin` / `McpToolCallEnd` -- MCP 工具调用
- `WebSearchBegin` / `WebSearchEnd` -- Web 搜索
- `ImageGenerationBegin` / `ImageGenerationEnd` -- 图片生成

**审批请求**：
- `ExecApprovalRequest` / `ApplyPatchApprovalRequest` -- 命令和补丁审批
- `RequestPermissions` / `RequestUserInput` / `ElicitationRequest` -- 权限和用户输入
- `DynamicToolCallRequest` -- 动态工具请求

**系统事件**：
- `SessionConfigured` / `TokenCount` / `ContextCompacted` -- 会话配置和状态
- `Error` / `Warning` / `StreamError` -- 错误处理
- `ShutdownComplete` -- 关闭完成

**关键设计**：每个 Event 都通过 `id` 字段与触发它的 Submission 关联。这实现了请求-响应的追踪，而不需要同步等待。

## 2. Session：Agent 循环的核心状态容器

### 2.1 Session Struct

```rust
// core/src/codex.rs:824-846
pub(crate) struct Session {
    pub(crate) conversation_id: ThreadId,
    tx_event: Sender<Event>,
    agent_status: watch::Sender<AgentStatus>,
    state: Mutex<SessionState>,
    pub(crate) active_turn: Mutex<Option<ActiveTurn>>,
    mailbox: Mailbox,
    mailbox_rx: Mutex<MailboxReceiver>,
    idle_pending_input: Mutex<Vec<ResponseInputItem>>,
    pub(crate) services: SessionServices,
    js_repl: Arc<JsReplHandle>,
    next_internal_sub_id: AtomicU64,
    // ...
}
```

Session 持有的关键状态：

| 字段 | 用途 |
|------|------|
| `active_turn` | 当前活跃的 turn，同一时间只有一个 |
| `mailbox/mailbox_rx` | Agent 间通信的收件箱 |
| `idle_pending_input` | 空闲期间积压的输入 |
| `state` | 会话级配置和历史 |
| `services` | 共享服务（模型客户端、MCP 管理器等） |

**单 turn 约束**：Session 的注释明确说明 "A session has at most 1 running task at a time"。这是与 Claude Code 的重要区别 -- Codex 选择了严格的串行 turn 模型，而非并行 agent 模型。

### 2.2 TurnContext

```rust
// core/src/codex.rs:864-910
pub(crate) struct TurnContext {
    pub(crate) sub_id: String,
    pub(crate) model_info: ModelInfo,
    pub(crate) approval_policy: Constrained<AskForApproval>,
    pub(crate) sandbox_policy: Constrained<SandboxPolicy>,
    pub(crate) tools_config: ToolsConfig,
    pub(crate) features: ManagedFeatures,
    // ... 30+ 个字段
}
```

TurnContext 是一个重量级对象，携带了 turn 执行所需的全部上下文。注意 `Constrained<T>` 类型 -- 这是一个封装类型，表示策略值受到约束（可以被上级策略覆盖或锁定）。

## 3. submission_loop：事件驱动的主循环

### 3.1 循环结构

主循环在 `core/src/codex.rs:4624` 的 `submission_loop` 函数中：

```rust
async fn submission_loop(sess: Arc<Session>, config: Arc<Config>, rx_sub: Receiver<Submission>) {
    while let Ok(sub) = rx_sub.recv().await {
        let should_exit = async {
            match sub.op.clone() {
                Op::Interrupt => { handlers::interrupt(&sess).await; false }
                Op::UserInput { .. } | Op::UserTurn { .. } => {
                    handlers::user_input_or_turn(&sess, sub.id, sub.op).await;
                    false
                }
                Op::ExecApproval { id, decision, .. } => {
                    handlers::exec_approval(&sess, id, turn_id, decision).await;
                    false
                }
                // ... 30+ 个分支
                Op::Shutdown => handlers::shutdown(&sess, sub.id).await,
                _ => false,  // 未知操作被忽略（non_exhaustive）
            }
        }.await;
        if should_exit { break; }
    }
    sess.guardian_review_session.shutdown().await;
}
```

**设计分析**：

1. **单线程事件循环**：所有 Submission 在同一个 tokio task 中串行处理。这消除了对 Session 内部状态的并发竞争，简化了状态管理。

2. **返回值语义**：每个 handler 返回 `bool`，只有 `Shutdown` 返回 `true` 导致循环退出。其他所有操作（包括 `Interrupt`）都不终止循环。

3. **non_exhaustive 兼容**：最后的 `_ => false` 分支确保新增的 Op 类型不会导致旧版本崩溃，体现了向前兼容性考虑。

### 3.2 用户输入处理流程

`user_input_or_turn` handler 揭示了 turn 的启动逻辑：

```rust
pub async fn user_input_or_turn(sess: &Arc<Session>, sub_id: String, op: Op) {
    // 1. 从 Op 中提取 items 和配置更新
    let (items, updates, metadata) = match op { ... };

    // 2. 创建新的 TurnContext（应用配置更新）
    let Ok(current_context) = sess.new_turn_with_sub_id(sub_id, updates).await else { return };

    // 3. 尝试向活跃 turn 追加输入（steer），或启动新 turn
    match sess.steer_input(items, ...).await {
        Ok(_) => { /* 成功追加到运行中的 turn */ }
        Err(SteerInputError::NoActiveTurn(items)) => {
            // 没有活跃 turn，启动新 task
            sess.spawn_task(
                Arc::clone(&current_context),
                items,
                RegularTask::new(),
            ).await;
        }
        Err(err) => { /* 发送错误事件 */ }
    }
}
```

这个分支逻辑展示了两个执行路径：

- **Steer 路径**：当前有活跃 turn 时，用户输入被追加到该 turn 的 pending input 中。这允许用户在模型思考时提供额外信息（如"请也考虑错误处理"）。
- **New Task 路径**：没有活跃 turn 时，创建新 task。

## 4. Task 系统与 Turn 生命周期

### 4.1 SessionTask Trait

```rust
// core/src/tasks/mod.rs:130-168
pub(crate) trait SessionTask: Send + Sync + 'static {
    fn kind(&self) -> TaskKind;
    fn span_name(&self) -> &'static str;
    fn run(
        self: Arc<Self>,
        session: Arc<SessionTaskContext>,
        ctx: Arc<TurnContext>,
        input: Vec<UserInput>,
        cancellation_token: CancellationToken,
    ) -> impl Future<Output = Option<String>> + Send;

    fn abort(&self, session: ..., ctx: ...) -> impl Future<Output = ()> + Send { ... }
}
```

Task 类型有五种实现：

| Task | 用途 | TaskKind |
|------|------|----------|
| `RegularTask` | 常规用户对话 turn | Regular |
| `ReviewTask` | Guardian 审查 turn | Review |
| `CompactTask` | 上下文压缩 | Compact |
| `UndoTask` | 撤销操作 | - |
| `GhostSnapshotTask` | 快照操作 | - |
| `UserShellCommandTask` | 用户 shell 命令 | - |

### 4.2 spawn_task 与 abort_all_tasks

```rust
// core/src/tasks/mod.rs:228-237
pub async fn spawn_task<T: SessionTask>(self: &Arc<Self>, ...) {
    self.abort_all_tasks(TurnAbortReason::Replaced).await;  // 先终止旧任务
    self.clear_connector_selection().await;
    self.start_task(turn_context, input, task).await;        // 再启动新任务
}
```

`spawn_task` 的第一步就是 `abort_all_tasks`。这保证了任何时刻最多只有一个活跃 task。终止原因 `TurnAbortReason::Replaced` 表示新任务取代了旧任务。

### 4.3 start_task 的内部流程

```rust
async fn start_task<T: SessionTask>(self: &Arc<Self>, ...) {
    // 1. 记录 turn 开始时间和初始 token 用量
    let token_usage_at_turn_start = self.total_token_usage().await.unwrap_or_default();

    // 2. 创建 CancellationToken（支持嵌套取消）
    let cancellation_token = CancellationToken::new();
    let done = Arc::new(Notify::new());

    // 3. 收集积压输入（queued items + mailbox items）
    let queued_response_items = self.take_queued_response_items_for_next_turn().await;
    let mailbox_items = self.get_pending_input().await;

    // 4. 在 tokio task 中执行 task.run()
    let handle = tokio::spawn(async move {
        let last_agent_message = task_for_run.run(...).await;
        sess.flush_rollout().await;              // 刷新持久化
        if !task_cancellation_token.is_cancelled() {
            sess.on_task_finished(...).await;    // 统一完成处理
        }
        done_clone.notify_waiters();
    });

    // 5. 注册 running task
    turn.add_task(RunningTask { done, handle, cancellation_token, ... });
}
```

**关键细节**：

- **CancellationToken 嵌套**：`cancellation_token.child_token()` 创建子 token。取消父 token 会级联取消所有子 token，但子 token 的取消不影响父 token。这实现了精确的中断控制。
- **Notify 信号**：`done` 用于通知等待者 task 已完成。在 `abort_all_tasks` 中，先取消 token，再等待 `done`（或超时 100ms）。
- **Rollout 持久化**：每次 task 结束后都 flush rollout（JSONL 格式的对话记录）。

### 4.4 abort_all_tasks 的优雅中断

```rust
// core/src/tasks/mod.rs:385-397
pub async fn abort_all_tasks(self: &Arc<Self>, reason: TurnAbortReason) {
    if let Some(mut active_turn) = self.take_active_turn().await {
        for task in active_turn.drain_tasks() {
            self.handle_task_abort(task, reason.clone()).await;
        }
        active_turn.clear_pending().await;  // 清除待处理审批
    }
    if reason == TurnAbortReason::Interrupted {
        self.maybe_start_turn_for_pending_work().await;  // 检查是否有积压工作
    }
}
```

`handle_task_abort` 的中断策略：

```rust
async fn handle_task_abort(self: &Arc<Self>, task: RunningTask, reason: TurnAbortReason) {
    task.cancellation_token.cancel();           // 1. 发出取消信号

    select! {
        _ = task.done.notified() => { }         // 2a. 等待优雅退出
        _ = tokio::time::sleep(Duration::from_millis(100)) => {
            warn!("task didn't complete gracefully after 100ms");
        }
    }

    task.handle.abort();                        // 3. 强制终止 tokio task

    session_task.abort(session_ctx, ...).await; // 4. 自定义清理

    // 5. 如果是用户中断，记录中断标记到历史
    if reason == TurnAbortReason::Interrupted {
        let marker = interrupted_turn_history_marker();
        self.record_into_history(&[marker], ...).await;
    }

    // 6. 发送 TurnAborted 事件
    self.send_event(..., EventMsg::TurnAborted(...)).await;
}
```

**三阶段中断**：取消信号 -> 100ms 优雅等待 -> 强制 abort。这个设计给正在执行的工具调用（如文件写入）一个完成当前操作的机会，同时保证不会无限等待。

**中断历史标记**：用户中断会被记录为一个特殊的 user message：

```text
<turn_aborted>
The user interrupted the previous turn on purpose. Any running unified exec
processes may still be running in the background.
</turn_aborted>
```

这让模型在后续 turn 中知道之前发生了什么，避免在不知情的情况下继续被中断的操作。

## 5. RegularTask：核心 Turn 执行循环

### 5.1 RegularTask.run

```rust
// core/src/tasks/regular.rs:36-83
async fn run(self: Arc<Self>, session: ..., ctx: ..., input: ..., cancellation_token: ...) -> Option<String> {
    // 1. 发送 TurnStarted 事件
    sess.send_event(ctx.as_ref(), EventMsg::TurnStarted(...)).await;

    // 2. 消费 prewarm（预热的模型连接）
    let prewarmed_client_session = sess.consume_startup_prewarm_for_regular_turn(...).await;

    // 3. 循环执行 run_turn，直到没有更多 pending input
    let mut next_input = input;
    let mut prewarmed_client_session = prewarmed_client_session;
    loop {
        let last_agent_message = run_turn(
            Arc::clone(&sess), Arc::clone(&ctx),
            next_input, prewarmed_client_session.take(),
            cancellation_token.child_token(),
        ).await;

        if !sess.has_pending_input().await { return last_agent_message; }
        next_input = Vec::new();  // 后续轮次没有新的用户输入
    }
}
```

**循环设计**：RegularTask 内部有一个循环。首次迭代使用用户输入，后续迭代仅在模型执行完一轮后发现有新的 pending input（如 steer 输入或工具调用结果需要跟进）时才继续。

### 5.2 run_turn：单次模型调用的完整流程

`run_turn`（`core/src/codex.rs:5979`）是整个系统中最复杂的函数之一，约 500 行，包含以下阶段：

**阶段一：Pre-sampling Compact**

```rust
let pre_sampling_compacted = match run_pre_sampling_compact(&sess, &turn_context).await {
    Ok(result) => result,
    Err(_) => { error!("Failed to run pre-sampling compact"); return None; }
};
```

在构建 prompt 之前先检查是否需要压缩上下文。触发条件：
1. **Context Limit**：当前 token 用量超过模型的 auto_compact_limit。
2. **Model Downshift**：从大 context window 模型切换到小模型时，用旧模型先压缩。

**阶段二：上下文构建**

```rust
// 收集 skill/plugin/connector mentions
let mentioned_skills = collect_explicit_skill_mentions(&input, ...);
let mentioned_plugins = collect_explicit_plugin_mentions(&input, ...);
let explicitly_enabled_connectors = collect_explicit_app_ids(&input);

// 运行 session start hooks 和 user prompt submit hooks
if run_pending_session_start_hooks(&sess, &turn_context).await { return None; }
let user_prompt_submit_outcome = run_user_prompt_submit_hooks(...).await;

// 记录用户消息到历史
sess.record_user_prompt_and_emit_turn_item(...).await;
```

**阶段三：采样循环（核心循环）**

```rust
loop {
    // 3a. 检查 pending input（steer 输入）
    let pending_input = if can_drain_pending_input {
        sess.get_pending_input().await
    } else { Vec::new() };

    // 3b. 通过 hook 系统检查 pending input
    for pending_input_item in pending_input {
        match inspect_pending_input(&sess, &turn_context, pending_input_item).await {
            PendingInputHookDisposition::Accepted(pending_input) => { /* 记录 */ }
            PendingInputHookDisposition::Blocked { additional_contexts } => { /* 阻止 */ }
        }
    }

    // 3c. 构建模型输入
    let sampling_request_input = sess.clone_history().await.for_prompt(...);

    // 3d. 发送模型请求（含重试逻辑）
    match run_sampling_request(...).await {
        Ok(output) => {
            // 检查 token 限制 -> 自动压缩
            // 检查 needs_follow_up -> 继续循环
            // 否则运行 stop hooks -> 退出
        }
        Err(CodexErr::TurnAborted) => break,
        Err(e) => { /* 错误处理 */ break }
    }
}
```

**自动压缩策略**：模型返回后检查 token 用量。如果超过 `auto_compact_limit` 且还有 follow-up 需求，触发 mid-turn 压缩：

```rust
if token_limit_reached && needs_follow_up {
    run_auto_compact(&sess, &turn_context, ..., CompactionPhase::MidTurn).await;
    client_session.reset_websocket_session();  // 压缩后重置 WebSocket
    continue;
}
```

**Stop Hook 机制**：当模型完成且不需要 follow-up 时，运行 stop hooks。如果 hook 要求继续，设置 `stop_hook_active = true` 并继续循环。这允许外部系统在模型完成后注入额外指令。

## 6. 模型调用与流式处理

### 6.1 run_sampling_request 的重试策略

```rust
// core/src/codex.rs:6815-6901
let mut retries = 0;
loop {
    match try_run_sampling_request(...).await {
        Ok(output) => return Ok(output),
        Err(CodexErr::ContextWindowExceeded) => { /* 标记满载 */ return Err(...) }
        Err(CodexErr::UsageLimitReached(e)) => { /* 更新限速 */ return Err(...) }
        Err(err) if !err.is_retryable() => return Err(err),
        Err(err) => {
            // 可重试错误：WebSocket 断连、临时网络错误等
            if retries >= max_retries
                && client_session.try_switch_fallback_transport(...)
            {
                // 重试次数用尽，尝试从 WebSocket 降级到 HTTPS
                retries = 0;
                continue;
            }
            if retries < max_retries {
                retries += 1;
                tokio::time::sleep(backoff(retries)).await;
            } else {
                return Err(err);
            }
        }
    }
}
```

**双策略重试**：
1. **指数退避**：在相同传输协议内重试，使用 `backoff()` 计算 delay。
2. **协议降级**：WebSocket 重试用尽后，自动降级到 HTTPS 传输。这是 `ModelClientSession` 的内置能力。

### 6.2 try_run_sampling_request 的流式处理

```rust
// core/src/codex.rs:7579-7610
let mut stream = client_session.stream(prompt, &model_info, ...).await??;
let mut in_flight: FuturesOrdered<BoxFuture<'static, CodexResult<ResponseInputItem>>> = ...;
let mut needs_follow_up = false;
let mut active_item: Option<TurnItem> = None;

loop {
    let event = match stream.next().await { ... };

    match event {
        ResponseEvent::Created => {}
        ResponseEvent::OutputItemDone(item) => {
            let output_result = handle_output_item_done(ctx, item, ...).await?;
            if let Some(tool_future) = output_result.tool_future {
                in_flight.push_back(tool_future);  // 工具调用异步执行
            }
            needs_follow_up |= output_result.needs_follow_up;
        }
        ResponseEvent::OutputItemAdded(item) => {
            // 处理流式输出的开始（增量 delta）
        }
        // ... 其他事件
    }
}
```

**FuturesOrdered**：工具调用通过 `FuturesOrdered` 管理并发执行。不同于 `FuturesUnordered`，它保持工具调用的完成顺序。但实际上，Codex 使用了 `ToolCallRuntime` 来管理工具的并行执行策略。

**流式事件映射**：API 的 `ResponseEvent` 被映射为内部的 `EventMsg`：
- `OutputItemAdded` -> `AgentMessageDelta` / `AgentReasoningDelta`（增量输出）
- `OutputItemDone` -> `AgentMessage` / `TurnItem`（完整输出）
- 工具调用完成 -> 对应的 `Begin/End` 事件对

## 7. Agent 状态机

### 7.1 AgentStatus

```rust
// protocol/src/protocol.rs:1760-1776
pub enum AgentStatus {
    PendingInit,                      // 等待初始化
    Running,                          // 正在执行
    Interrupted,                      // 被中断（可继续接收输入）
    Completed(Option<String>),        // 完成（含最后消息）
    Errored(String),                  // 错误
    Shutdown,                         // 已关闭
    NotFound,                         // 未找到
}
```

状态转换由事件驱动：

```rust
// core/src/agent/status.rs
pub(crate) fn agent_status_from_event(msg: &EventMsg) -> Option<AgentStatus> {
    match msg {
        EventMsg::TurnStarted(_) => Some(AgentStatus::Running),
        EventMsg::TurnComplete(ev) => Some(AgentStatus::Completed(ev.last_agent_message.clone())),
        EventMsg::TurnAborted(ev) => match ev.reason {
            TurnAbortReason::Interrupted => Some(AgentStatus::Interrupted),
            _ => Some(AgentStatus::Errored(...)),
        },
        EventMsg::Error(ev) => Some(AgentStatus::Errored(ev.message.clone())),
        EventMsg::ShutdownComplete => Some(AgentStatus::Shutdown),
        _ => None,
    }
}
```

`is_final` 函数定义了终止状态：`Completed`、`Errored`、`Shutdown`、`NotFound`。

### 7.2 Turn 的状态机

Turn 的生命周期可以概括为：

```text
PendingInit
    |
    v (收到 UserInput/UserTurn)
TurnStarted
    |
    v (RegularTask.run)
Running (循环: run_turn -> run_sampling_request -> 流式处理)
    |                |
    | (完成)         | (中断)
    v                v
TurnComplete    TurnAborted(Interrupted)
    |                |
    v                v
Completed       Interrupted (可接收新输入)
                     |
                     v (收到新输入)
                  TurnStarted -> Running -> ...
```

`TurnAbortReason` 有三种：
- **Interrupted** -- 用户主动中断，session 进入 Interrupted 状态，可继续接收输入
- **Replaced** -- 新任务取代旧任务，旧任务被终止
- **ReviewEnded** -- 审查模式结束

## 8. 审批系统与 TurnState

TurnState 管理着 turn 内部的等待状态：

```rust
// core/src/state/turn.rs:97-109
pub(crate) struct TurnState {
    pending_approvals: HashMap<String, oneshot::Sender<ReviewDecision>>,
    pending_request_permissions: HashMap<String, oneshot::Sender<RequestPermissionsResponse>>,
    pending_user_input: HashMap<String, oneshot::Sender<RequestUserInputResponse>>,
    pending_elicitations: HashMap<(String, RequestId), oneshot::Sender<ElicitationResponse>>,
    pending_dynamic_tools: HashMap<String, oneshot::Sender<DynamicToolResponse>>,
    pending_input: Vec<ResponseInputItem>,
    mailbox_delivery_phase: MailboxDeliveryPhase,
    // ...
}
```

**oneshot channel 模式**：每种审批请求都通过 `oneshot::Sender/Receiver` 实现。工具执行需要审批时，创建一个 oneshot channel，将 Sender 存入 TurnState，Receiver 在工具执行路径上 await。用户通过 `Op::ExecApproval` 等操作发送决策，handler 调用 `remove_pending_approval` 拿到 Sender 并发送结果。

**MailboxDeliveryPhase**：控制 Agent 间消息是否应该在当前 turn 内处理：
- `CurrentTurn` -- 消息可以被当前 turn 消费
- `NextTurn` -- turn 已输出最终结果，消息留给后续 turn

这个状态机解决了多 Agent 通信中的时序问题：当模型已经给出最终回答后，迟到的子 Agent 消息不应该修改已经展示给用户的内容。

## 9. 与 Claude Code Agent 循环的对比

### 9.1 架构差异

| 维度 | Codex CLI | Claude Code |
|------|-----------|-------------|
| **循环模型** | 双队列消息传递（async channel） | 同步函数调用循环 |
| **并发模型** | 单 task 串行，CancellationToken 中断 | 递归 agent 调用，AbortController |
| **状态管理** | Mutex<SessionState> + watch<AgentStatus> | 闭包 + 函数参数传递 |
| **输入通道** | bounded channel (512) | 函数参数 |
| **输出通道** | unbounded channel | 返回值 + 回调 |
| **工具编排** | FuturesOrdered (保序并发) | 串行执行 |
| **审批机制** | oneshot channel + Op 路由 | Promise resolve |
| **中断机制** | CancellationToken (3阶段) | AbortController |

### 9.2 设计差异的根本原因

**协议需求**：Codex CLI 需要支持多种前端（TUI、VS Code Extension、App Server），因此选择了消息传递模型。消息传递天然支持远程通信（前端可以不在同一进程）。

**类型安全**：Codex 的 `Op` 和 `EventMsg` 都是 serde 兼容的枚举，可以直接序列化/反序列化。Claude Code 使用 TypeScript 的类型系统在内存中保证安全，但没有跨进程通信的需求。

**语言特性**：Rust 的所有权模型使得共享可变状态成本更高，因此 Codex 倾向于通过 channel 传递状态变更。TypeScript 没有这个约束，闭包捕获变量更自然。

### 9.3 各自的优劣

**Codex 的消息传递模型**：

优势：
- 天然支持多前端（TUI、IDE、Web）
- 更好的背压控制（bounded channel）
- 事件可序列化，便于持久化和回放
- 分布式追踪（W3C Trace Context）更容易集成

劣势：
- 调试更复杂（异步消息流难以跟踪）
- 状态分散在 channel 两端
- 需要额外的关联机制（Submission.id <-> Event.id）

**Claude Code 的同步模型**：

优势：
- 代码直观，调用栈清晰
- 状态集中在闭包中
- 调试更容易（同步断点）

劣势：
- 不天然支持多前端
- 缺乏背压机制
- 状态依赖闭包捕获，难以持久化

## 10. 关键设计洞察

### 10.1 Turn 的原子性

Codex 的 turn 是原子执行单位。一次 Submission 触发一个 turn，turn 内部可能有多次模型调用（auto-compact 重试、stop hook 循环），但对外只暴露 TurnStarted/TurnComplete/TurnAborted 三个事件。这种封装让前端不需要关心内部的复杂性。

### 10.2 渐进式中断

中断不是瞬间完成的。三阶段设计（取消信号 -> 100ms 优雅等待 -> 强制 abort）体现了对工具执行副作用的尊重。文件写入、shell 命令等操作不应该被突然截断。

### 10.3 Pre-warm 机制

`consume_startup_prewarm_for_regular_turn` 揭示了一个性能优化：在用户输入之前就预热模型连接。这减少了首次响应的延迟（TTFT），尤其是 WebSocket 连接建立的开销。

### 10.4 双层循环设计

```text
submission_loop (进程级，一直运行到 Shutdown)
  └── RegularTask.run (task级，可能有多次循环)
       └── run_turn (turn级，可能有多次模型调用)
            └── run_sampling_request (请求级，含重试)
                 └── try_run_sampling_request (单次请求)
```

每一层都有独立的退出条件和重试逻辑。这种分层让关注点分离：外层关心 turn 的完整性，内层关心单次请求的可靠性。

### 10.5 Mailbox 系统

```rust
// core/src/agent/mailbox.rs
pub(crate) struct Mailbox {
    tx: mpsc::UnboundedSender<InterAgentCommunication>,
    next_seq: AtomicU64,
    seq_tx: watch::Sender<u64>,
}
```

Mailbox 是 Agent 间通信的核心。`trigger_turn` 标志决定消息是否应该唤醒空闲的 session。`next_seq` 提供单调递增的序列号，允许订阅者检测新消息。这是观察者模式与消息队列的结合。
