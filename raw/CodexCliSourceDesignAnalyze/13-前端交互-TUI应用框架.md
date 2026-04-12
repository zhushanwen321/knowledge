# 13 - 前端交互：TUI 应用框架

## 概述

Codex CLI 的 TUI（Terminal User Interface）层是一个基于 ratatui + crossterm 构建的全功能终端应用框架，负责用户输入、渲染输出、事件分发和会话管理。它不只是一个"展示层"，而是整个 Codex CLI 用户交互的核心编排器。

核心源码集中在 `codex-rs/tui/src/` 目录下，总代码量约 58K 行，其中 `app.rs`（11,145 行）和 `chatwidget.rs`（11,361 行）两个巨文件占据了近 40%。

本文重点分析 TUI 的应用框架层面，即事件循环、事件分发、TUI 与后端的集成架构。ChatWidget 的内部组件化设计将在下一篇文章中详细展开。

## 1. App 主循环架构

### 1.1 整体结构

`app.rs` 有 11,145 行，但并非一个混乱的单体文件。它的内部通过 `mod` 声明了 5 个子模块来组织职责：

| 子模块 | 职责 |
|--------|------|
| `agent_navigation` | 多 Agent 线程间的导航状态管理 |
| `app_server_adapter` | 与 App Server 的适配层 |
| `app_server_requests` | 发往 App Server 的异步请求管理 |
| `loaded_threads` | 已加载线程的查找和管理 |
| `pending_interactive_replay` | 交互式重放状态（线程切换时恢复 pending 的审批请求等） |

文件内部的组织结构可以理解为以下几个层次：

1. **类型定义区**（行 1-530）：import、辅助结构体（`AppExitInfo`、`ExitReason`、`ThreadEventStore`、`ThreadEventChannel` 等）
2. **工具函数区**（行 530-1080）：模型迁移、技能警告、配置警告等纯函数
3. **App 结构体定义**（行 946-1014）：核心状态
4. **App 方法实现**（行 1083-6333）：全部业务逻辑，按职责分布在约 5000 行的 `impl App` 中
5. **测试区**（行 6334-11145）：`mod tests`

### 1.2 App 结构体

`App` 是 TUI 层的核心状态机，持有所有运行时状态：

```rust
// codex-rs/tui/src/app.rs:946
pub(crate) struct App {
    // UI 核心
    chat_widget: ChatWidget,           // 主聊天组件（11K行的组件树根）
    transcript_cells: Vec<Arc<dyn HistoryCell>>,  // 历史记录单元格
    overlay: Option<Overlay>,          // 覆盖层（diff 查看器等）

    // 事件系统
    app_event_tx: AppEventSender,      // 应用事件发送器

    // 配置
    config: Config,                    // 当前配置
    active_profile: Option<String>,    // 当前 profile
    model_catalog: Arc<ModelCatalog>,  // 模型目录

    // 多线程管理
    thread_event_channels: HashMap<ThreadId, ThreadEventChannel>,
    thread_event_listener_tasks: HashMap<ThreadId, JoinHandle<()>>,
    active_thread_id: Option<ThreadId>,
    primary_thread_id: Option<ThreadId>,
    agent_navigation: AgentNavigationState,

    // App Server 集成
    pending_app_server_requests: PendingAppServerRequests,
    environment_manager: Arc<EnvironmentManager>,
    remote_app_server_url: Option<String>,

    // 其他子系统
    file_search: FileSearchManager,
    feedback: CodexFeedback,
    backtrack: BacktrackState,
    session_telemetry: SessionTelemetry,
    // ...
}
```

关键设计点：

- `chat_widget` 是独立的组件树根，拥有自己的渲染和事件处理逻辑
- 线程管理通过 `HashMap<ThreadId, ThreadEventChannel>` 支持多 Agent 并发
- `pending_app_server_requests` 管理所有发往 App Server 的异步请求

### 1.3 主循环

App 的主循环在 `App::run()` 方法中（行 3594-3995）。这是一个基于 `tokio::select!` 的四路复用事件循环：

```text
                    tokio::select!
                        |
          +-------------+-------------+-------------+
          |             |             |             |
    app_event_rx   active_thread_rx  tui_events  app_server.next_event()
          |             |             |             |
    handle_event   handle_active   handle_tui   handle_app_server
                   _thread_event   _event        _event
```

核心循环代码结构：

```rust
// 简化后的核心循环
loop {
    let control = select! {
        // 1. 应用层事件（来自内部组件的状态变更请求）
        Some(event) = app_event_rx.recv() => {
            app.handle_event(tui, &mut app_server, event).await
        }
        // 2. 活跃线程事件（来自 App Server 的通知/请求）
        active = active_thread_rx.recv() => {
            app.handle_active_thread_event(tui, &mut app_server, event).await
        }
        // 3. TUI 事件（键盘、粘贴、重绘）
        Some(event) = tui_events.next() => {
            app.handle_tui_event(tui, &mut app_server, event).await
        }
        // 4. App Server 全局事件流
        app_server_event = app_server.next_event() => {
            app.handle_app_server_event(&app_server, event).await
        }
    };

    match control {
        AppRunControl::Continue => {}
        AppRunControl::Exit(reason) => break Ok(reason),
    }
}
```

这四个事件源的优先级由 `tokio::select!` 的公平性保证，但存在隐含的优先级关系：

1. **TUI 事件**（键盘/重绘）和 **App 事件**共享最高优先级
2. **活跃线程事件**和 **App Server 全局事件**作为后台数据流

每个事件处理方法返回 `Result<AppRunControl>`，其中 `AppRunControl::Exit(ExitReason)` 可以中断循环。

### 1.4 启动流程

`App::run()` 的启动阶段（行 3594-3880）做了大量准备工作：

```text
run_main (lib.rs)
  |-- 解析 CLI 参数
  |-- 加载配置
  |-- start_app_server()        // 启动嵌入式/远程 App Server
  |-- run_onboarding_app()      // 如果需要，运行 Onboarding
  |-- 处理 resume/fork 逻辑     // 根据 CLI 参数决定会话类型
  |-- App::run()                // 进入主循环
       |-- bootstrap()          // 获取账户信息、可用模型
       |-- 处理模型迁移提示
       |-- 创建 ChatWidget
       |-- 启动线程（start_thread / resume_thread / fork_thread）
       |-- 进入 select! 循环
```

值得注意的设计：启动阶段根据 `SessionSelection` 枚举处理三种会话类型：

| 类型 | 描述 | 触发条件 |
|------|------|----------|
| `StartFresh` | 全新会话 | 默认启动 |
| `Resume(target)` | 恢复已有会话 | `--resume` 参数 |
| `Fork(target)` | 分叉已有会话 | `--fork` 参数 |

## 2. 事件分发系统

### 2.1 三层事件架构

Codex CLI 的 TUI 事件系统分为三层：

```text
crossterm Event (终端原始事件)
    |
    v
TuiEvent (终端 UI 事件)
    |
    v
AppEvent (应用逻辑事件)
```

**第一层：crossterm Event** -- 操作系统/终端模拟器产生的原始事件（键盘、鼠标、焦点、粘贴、终端大小变化等）。由 `EventBroker` 统一管理。

**第二层：TuiEvent** -- 经过 `TuiEventStream` 过滤和映射后的 UI 事件：

```rust
// codex-rs/tui/src/tui.rs:274
pub enum TuiEvent {
    Key(KeyEvent),     // 键盘事件
    Paste(String),     // 粘贴事件
    Draw,              // 重绘请求
}
```

映射规则（在 `TuiEventStream::map_crossterm_event` 中）：

| crossterm Event | TuiEvent | 说明 |
|-----------------|----------|------|
| `Event::Key` | `TuiEvent::Key` | 直接传递 |
| `Event::Paste` | `TuiEvent::Paste` | 直接传递 |
| `Event::Resize` | `TuiEvent::Draw` | 触发重绘 |
| `Event::FocusGained` | `TuiEvent::Draw` | 触发重绘 + 更新调色板 |
| `Event::FocusLost` | `None`（丢弃） | 仅更新焦点状态 |
| 其他（鼠标等） | `None`（丢弃） | 不使用 |

**第三层：AppEvent** -- 应用层逻辑事件，是组件与 App 主循环之间的通信协议。定义在 `app_event.rs`（635 行），包含约 90 种事件变体。

### 2.2 AppEvent 类型体系

`AppEvent` 枚举的变体可以按职责分为以下几类：

**会话管理**

```rust
NewSession,                          // 新建会话
ClearUi,                             // 清屏并新建会话
OpenResumePicker,                    // 打开会话恢复选择器
ResumeSessionByIdOrName(String),     // 按 ID/名称恢复会话
ForkCurrentSession,                  // 分叉当前会话
Exit(ExitMode),                      // 退出（ShutdownFirst / Immediate）
FatalExitRequest(String),            // 致命错误退出
```

**Agent 操作**

```rust
CodexOp(Op),                         // 向 Agent 发送操作
SubmitThreadOp { thread_id, op },    // 向指定线程发送操作
OpenAgentPicker,                     // 打开 Agent 选择器
SelectAgentThread(ThreadId),         // 切换到指定 Agent 线程
```

**UI 更新**

```rust
InsertHistoryCell(Box<dyn HistoryCell>),  // 插入历史记录单元格
StartCommitAnimation,                     // 开始提交动画
StopCommitAnimation,                      // 停止提交动画
CommitTick,                               // 动画帧更新
```

**配置变更**

```rust
UpdateModel(String),                      // 更新模型
UpdateReasoningEffort(Option<ReasoningEffort>),  // 更新推理强度
UpdateAskForApprovalPolicy(AskForApproval),     // 更新审批策略
UpdateSandboxPolicy(SandboxPolicy),             // 更新沙箱策略
UpdateFeatureFlags { updates },                  // 更新特性标志
PersistModelSelection { model, effort },         // 持久化模型选择
```

**异步操作结果**

```rust
FileSearchResult { query, matches },       // 文件搜索结果
RateLimitsLoaded { origin, result },       // 速率限制加载结果
PluginsLoaded { cwd, result },             // 插件列表加载结果
DiffResult(String),                        // diff 计算结果
FeedbackSubmitted { ... },                 // 反馈提交结果
```

**覆盖层/弹窗**

```rust
OpenApprovalsPopup,                        // 打开审批弹窗
OpenSkillsList,                            // 打开技能列表
OpenPermissionsPopup,                      // 打开权限弹窗
OpenFeedbackNote { category, ... },        // 打开反馈输入
OpenAllModelsPopup { models },             // 打开模型选择器
```

### 2.3 事件发送器：AppEventSender

`AppEventSender`（`app_event_sender.rs`）是对 `UnboundedSender<AppEvent>` 的封装，提供了类型安全的便捷方法：

```rust
impl AppEventSender {
    pub fn send(&self, event: AppEvent) { ... }
    pub fn interrupt(&self) { ... }              // 发送中断 Op
    pub fn compact(&self) { ... }                // 发送压缩 Op
    pub fn set_thread_name(&self, name: String) { ... }
    pub fn review(&self, review_request: ReviewRequest) { ... }
    pub fn exec_approval(&self, thread_id, id, decision) { ... }
    // ...
}
```

设计要点：

- 使用 `UnboundedSender` 而非有界 channel，因为事件量不确定，背压控制由消费端（主循环）保证
- `send()` 方法吞掉发送错误并 log，避免组件层需要处理 channel 关闭的情况
- 每次发送前会调用 `session_log::log_inbound_app_event` 记录事件用于会话重放

### 2.4 事件处理的分发逻辑

`handle_event` 方法（行 4161 起）是一个巨大的 `match` 语句，每个 `AppEvent` 变体对应一段处理逻辑。其模式可以归纳为以下几种：

**直接委托模式**：事件直接转发给 `chat_widget` 处理

```rust
AppEvent::StartFileSearch(query) => {
    self.file_search.on_user_query(query);
}
AppEvent::FileSearchResult { query, matches } => {
    self.chat_widget.apply_file_search_result(query, matches);
}
```

**状态变更 + 刷新模式**：修改 App 状态，然后请求重绘

```rust
AppEvent::InsertHistoryCell(cell) => {
    self.transcript_cells.push(cell.clone());
    tui.insert_history_lines(display);
    // 注意：此处不显式 schedule_frame，
    // 因为 insert_history_lines 内部会触发
}
```

**异步操作启动模式**：发起异步请求，结果通过新的 AppEvent 回传

```rust
AppEvent::FetchPluginsList { cwd } => {
    self.fetch_plugins_list(app_server, cwd);
    // fetch_plugins_list 内部 spawn 异步任务，
    // 完成后发送 AppEvent::PluginsLoaded
}
```

**会话切换模式**：涉及线程的创建/销毁/切换

```rust
AppEvent::NewSession => {
    self.start_fresh_session_with_summary_hint(tui, app_server, None).await;
}
AppEvent::ForkCurrentSession => {
    // 保存摘要 -> fork_thread -> 替换 ChatWidget -> 显示摘要
}
```

## 3. TUI 框架层

### 3.1 Tui 结构体

`Tui`（`tui.rs`）是对底层终端操作的封装，管理 ratatui Terminal、事件流、帧调度和 alternate screen：

```rust
// codex-rs/tui/src/tui.rs:280
pub struct Tui {
    frame_requester: FrameRequester,
    draw_tx: broadcast::Sender<()>,
    event_broker: Arc<EventBroker>,
    pub terminal: Terminal,
    pending_history_lines: Vec<Line<'static>>,
    alt_saved_viewport: Option<Rect>,
    alt_screen_active: Arc<AtomicBool>,
    terminal_focused: Arc<AtomicBool>,
    enhanced_keys_supported: bool,
    notification_backend: Option<DesktopNotificationBackend>,
    notification_condition: NotificationCondition,
    is_zellij: bool,
    alt_screen_enabled: bool,
}
```

`Tui` 提供了几个关键能力：

**终端生命周期管理**

```rust
pub fn init() -> Result<Terminal>    // 初始化 raw mode + bracketed paste + keyboard enhancement
pub fn restore() -> Result<()>       // 恢复终端状态
```

**Alternate Screen 管理**

`enter_alt_screen()` / `leave_alt_screen()` 用于全屏覆盖层（diff 查看器、resume picker 等）。关键细节：当 `is_zellij == true` 时，使用 raw newline 替代 DECSTBM 序列进行滚动，因为 Zellij 不支持该序列。

**外部程序执行**

`with_restored()` 方法提供安全的"暂停 TUI -> 运行外部程序 -> 恢复 TUI"流程，用于打开外部编辑器等场景。它：
1. 暂停 crossterm 事件流（释放 stdin）
2. 离开 alternate screen
3. 恢复终端模式
4. 执行外部程序
5. 重新设置终端模式
6. 刷新 stdin 缓冲
7. 恢复 alternate screen
8. 恢复事件流

**绘制管线**

`draw()` 方法实现了一个精心设计的绘制流程：

```text
1. 准备 resume action（如果是 ^Z 恢复后）
2. 计算 pending viewport 调整（终端大小变化时）
3. stdout.sync_update {          // 同步更新，避免闪烁
     a. 应用 resume action
     b. 应用 viewport 调整
     c. 更新 inline viewport 高度
     d. 刷新 pending history lines（写入终端 scrollback）
     e. 如果需要，invalidate viewport
     f. terminal.draw(draw_fn)   // ratatui 标准绘制
   }
```

### 3.2 EventBroker

`EventBroker`（`tui/event_stream.rs`）是 crossterm 事件流的共享管理器，解决了一个关键问题：**stdin 独占**。

crossterm 的 `EventStream` 会在后台线程持续读取 stdin。当 TUI 需要运行外部程序（如编辑器）时，必须完全释放 stdin，而不仅仅是停止轮询。`EventBroker` 通过状态机实现这一点：

```text
EventBrokerState:
  Paused  -- 底层 EventStream 已 drop，stdin 完全释放
  Start   -- 下次 poll 时创建新的 EventStream
  Running -- EventStream 活跃，可读取事件
```

`pause_events()` 将状态设为 `Paused` 并 drop EventStream。`resume_events()` 将状态设为 `Start` 并通过 watch channel 唤醒等待中的 poller。

### 3.3 FrameRequester 和帧率控制

`FrameRequester` 采用 Actor 模式设计，将帧调度逻辑独立为一个 tokio task：

```text
Widget/Background Task
    |
    | schedule_frame() / schedule_frame_in(dur)
    v
FrameRequester (轻量 handle，可 clone)
    |
    | mpsc::UnboundedSender<Instant>
    v
FrameScheduler (独立 tokio task)
    |
    | 合并多个请求 + 限流 (120 FPS)
    |
    | broadcast::Sender<()>
    v
TUI Event Loop (TuiEvent::Draw)
```

帧率限制器（`FrameRateLimiter`）将帧率限制在 120 FPS（最小间隔约 8.33ms）。多个 `schedule_frame()` 调用会被合并为一个 `TuiEvent::Draw` 事件。

这个设计的精妙之处在于：**任何持有 `FrameRequester` 的组件都可以请求重绘，而不需要直接访问 TUI 主循环**。这使得组件可以自包含地管理自己的动画和状态更新。

### 3.4 TuiEventStream 的公平性

`TuiEventStream` 的 `Stream::poll_next` 实现了一个简单但有效的公平性机制：

```rust
fn poll_next(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Option<Self::Item>> {
    let draw_first = self.poll_draw_first;
    self.poll_draw_first = !self.poll_draw_first;  // 轮转

    if draw_first {
        // 先检查 draw，再检查 crossterm
    } else {
        // 先检查 crossterm，再检查 draw
    }
}
```

每次 poll 交替优先级，确保 draw 事件和输入事件都不会饿死。

## 4. Onboarding 与 Resume

### 4.1 Onboarding 流程

Onboarding 是新用户的引导流程，通过 `OnboardingScreen`（`onboarding/onboarding_screen.rs`）实现，包含三个步骤：

```text
Step::Welcome    -- 欢迎页面（ASCII 动画）
Step::Auth       -- 登录认证（ChatGPT 账号 / API Key）
Step::TrustDirectory -- 目录信任确认
```

每个步骤实现两个 trait：

- `KeyboardHandler` -- 处理键盘输入
- `StepStateProvider` -- 返回当前步骤状态（`Hidden` / `InProgress` / `Complete`）

Onboarding 有自己的事件循环，在 `run_onboarding_app` 中运行，与主 App 循环完全独立。这个设计保证了 onboarding 不会与主应用的事件处理互相干扰。

### 4.2 Resume / Fork Picker

`resume_picker.rs`（2,866 行）实现了会话选择器，支持两种操作：

- **Resume**：恢复已有会话，继续之前的对话
- **Fork**：分叉已有会话，创建一个副本继续对话

选择器的数据源是 App Server 的 `thread/list` RPC，支持分页（PAGE_SIZE = 25）和懒加载。

`SessionSelection` 枚举统一了所有入口的返回值：

```rust
pub enum SessionSelection {
    StartFresh,
    Resume(SessionTarget),
    Fork(SessionTarget),
    Exit,
}
```

Resume 和 Fork 在 `App::run()` 和 `run_ratatui_app` 中都可以触发，分别对应：
- CLI 参数：`--resume`、`--fork`
- 运行时命令：`/resume`、`/fork` slash command
- 选择器 UI：`OpenResumePicker` 事件

## 5. App 与 App Server 的集成

### 5.1 AppServerSession

`AppServerSession`（`app_server_session.rs`，1,432 行）是 TUI 层与 App Server 之间的桥梁，封装了所有 RPC 调用：

```text
App (TUI)
  |
  | 方法调用（start_thread, resume_thread, fork_thread, ...）
  v
AppServerSession
  |
  | ClientRequest via client.request_typed()
  v
AppServerClient
  |
  +-- InProcessAppServerClient (嵌入式)
  |       |
  |       | in-process channel
  |       v
  |   App Server (同进程)
  |
  +-- RemoteAppServerClient (远程)
          |
          | WebSocket
          v
      Remote App Server
```

`AppServerClient` 是一个枚举，支持两种模式：

- **嵌入式模式**：App Server 在同一进程内运行，通过 in-process channel 通信
- **远程模式**：通过 WebSocket 连接到远程 App Server

这种设计允许 TUI 实例作为远程 App Server 的前端，支持 `--remote ws://host:port` 参数。

### 5.2 线程事件流

每个线程（包括主线程和子 Agent 线程）都有独立的事件通道：

```text
ThreadEventChannel {
    sender: mpsc::Sender<ThreadBufferedEvent>,
    receiver: Option<mpsc::Receiver<ThreadBufferedEvent>>,
    store: Arc<Mutex<ThreadEventStore>>,   // 事件缓冲区
}
```

`ThreadBufferedEvent` 包含三类事件：

```rust
enum ThreadBufferedEvent {
    Notification(ServerNotification),       // 服务器主动推送的通知
    Request(ServerRequest),                 // 服务器请求用户交互
    HistoryEntryResponse(...),              // 历史记录查询响应
    FeedbackSubmission(...),                // 反馈提交结果
}
```

`ThreadEventStore` 维护了一个带容量限制的环形缓冲区，当缓冲区满时会驱逐最旧的事件。但它会特殊处理交互式请求（审批请求等），通过 `PendingInteractiveReplayState` 确保线程切换后这些请求能正确恢复。

### 5.3 数据流总结

一个完整的用户操作（如发送消息）的数据流：

```text
1. 用户在 ChatWidget 输入文本并按 Enter
2. ChatWidget 发送 AppEvent::CodexOp(Op::UserMessage{text}) 通过 AppEventSender
3. App::handle_event 收到 CodexOp，调用 submit_active_thread_op
4. AppServerSession.submit_op() 发送 ClientRequest 到 App Server
5. App Server 处理消息，启动 Agent 循环
6. App Server 通过 ServerNotification 推送事件（TurnStarted, AgentMessageChunk, ...）
7. ThreadEventChannel.sender 收到通知，存入 ThreadEventStore
8. App 主循环的 select! 收到 active_thread_rx 事件
9. App::handle_active_thread_event 更新 transcript_cells 和 ChatWidget
10. 触发 TuiEvent::Draw 重绘界面
```

## 6. 与 Claude Code CLI/TUI 的对比

### 6.1 TUI 框架选择

| 维度 | Codex CLI | Claude Code |
|------|-----------|-------------|
| 框架 | ratatui (Rust) | Ink (React for CLI) |
| 终端后端 | crossterm | Node.js 终端 API |
| 渲染模型 | 立即模式（每帧完整重绘） | 声明式（React diff） |
| 语言 | Rust | TypeScript |

**ratatui 的选择理由**：ratatui 是 Rust 生态中最成熟的 TUI 框架，提供立即模式的渲染模型 -- 每次调用 `terminal.draw()` 时，整个 viewport 被重新渲染。这与 Codex CLI 的实时流式输出场景（Agent 消息逐字到达）天然契合。

**Ink 的选择理由**：Claude Code 使用 Ink（一个基于 React 的 CLI 渲染框架），利用声明式组件模型。Ink 使用 Yoga 布局引擎，支持 Flexbox 布局，更适合构建复杂的嵌套 UI。

### 6.2 事件循环设计

| 维度 | Codex CLI | Claude Code |
|------|-----------|-------------|
| 循环实现 | `tokio::select!` 四路复用 | React 组件生命周期 + EventEmitter |
| 事件类型 | 枚举（约 90 种变体） | 字符串事件名 + 对象参数 |
| 类型安全 | 编译时保证 | 运行时 |
| 帧调度 | 独立 Actor + 120 FPS 限流 | React reconciliation |

Codex CLI 的事件系统完全由 Rust 枚举驱动，编译器保证所有事件变体都被处理。Claude Code 使用 JavaScript 的 EventEmitter 模式，灵活性更高但缺少编译时保证。

Codex CLI 的帧调度通过 `FrameRequester` Actor 实现自动合并和限流，这是 Rust 异步生态中常见的 Actor 模式。Claude Code 依赖 React 的 reconciliation 机制来避免不必要的重渲染。

### 6.3 组件化架构

| 维度 | Codex CLI | Claude Code |
|------|-----------|-------------|
| 组件模型 | 手动 impl Widget/WidgetRef | React 函数组件 |
| 状态管理 | 结构体字段 + 手动同步 | useState/useReducer |
| 组件通信 | AppEvent 枚举 | Props + Context |
| 组合方式 | 手动 Layout 计算 | JSX 嵌套 |

Codex CLI 的组件化是传统的 OOP 模式 -- 每个组件是一个结构体，实现 `Widget` 或 `WidgetRef` trait，手动在 `render` 方法中计算布局和绘制。组件间通过 `AppEventSender` 发送枚举事件通信。

Claude Code 的组件化借助 React 模型，组件是函数，状态通过 hooks 管理，组件树通过 JSX 嵌套。这种模式在开发效率上有优势，但在终端场景下（大量流式更新）可能面临性能挑战，因为每次状态变更都触发 reconciliation。

### 6.4 与后端的集成

| 维度 | Codex CLI | Claude Code |
|------|-----------|-------------|
| 通信方式 | JSON-RPC over channel/WebSocket | 函数调用 / IPC |
| 进程模型 | 可嵌入式 / 可远程 | 单进程 |
| 线程管理 | 多线程 HashMap | 主线程 + worker threads |

Codex CLI 的 TUI 和 App Server 之间有清晰的进程边界，通过 JSON-RPC 协议通信。这种设计天然支持远程模式（TUI 作为前端连接到远程 App Server），也为未来的多客户端场景（Web UI、IDE 插件）打下了基础。

Claude Code 的 TUI 和后端运行在同一进程中，通过直接的函数调用通信。这种设计更简单，但不支持远程模式。

## 7. 设计亮点与权衡

### 7.1 设计亮点

1. **EventBroker 的 stdin 管理**：通过 drop/recreate EventStream 的方式彻底释放 stdin，解决了 crossterm 与外部程序竞争 stdin 的经典问题。

2. **FrameRequester Actor**：将帧调度逻辑独立为 Actor，组件只需 clone 一个 handle 即可请求重绘。120 FPS 限流和请求合并对使用者完全透明。

3. **ThreadEventStore 的缓冲与重放**：在线程切换时保留交互式请求状态（审批、表单等），确保用户在切换回来时不会丢失 pending 的交互。

4. **统一的 SessionSelection 枚举**：将 StartFresh / Resume / Fork 三种启动模式统一为一个返回类型，简化了启动流程的控制逻辑。

5. **Alt screen 的 Zellij 兼容**：检测 Zellij 终端复用器，使用 raw newline 替代不受支持的 ANSI 序列。

### 7.2 设计权衡

1. **app.rs 的体量**：11K 行的单一文件虽然有内部的 mod 分割，但在可维护性上仍有挑战。好处是所有状态转换逻辑在一个文件中可见，坏处是阅读和导航困难。

2. **AppEvent 枚举的膨胀**：90+ 种变体的枚举在编译时类型安全，但每次添加新事件都需要修改枚举定义和 match 语句。随着功能增长，枚举可能会继续膨胀。

3. **UnboundedChannel 的选择**：`app_event_tx` 使用 unbounded channel 避免了背压管理的复杂性，但在极端情况下可能导致内存增长。这在实践中不是问题，因为事件消费速度（每帧一次 select）远快于事件产生速度。

4. **立即模式渲染**：ratatui 的立即模式每帧重绘整个 viewport，在流式输出频繁更新时性能开销高于增量渲染。但考虑到终端渲染本身的瓶颈（终端模拟器的刷新率），这不是实际性能问题。
