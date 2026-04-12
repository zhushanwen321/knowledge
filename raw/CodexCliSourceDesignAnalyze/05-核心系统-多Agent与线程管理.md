# 05 - 核心系统：多 Agent 与线程管理

## 概述

Codex CLI 的多 Agent 系统建立在 Thread（线程）这一核心抽象之上。与 Claude Code 的子代理（SubAgent）模式不同，Codex 采用了一种更结构化的方案：每个 Agent 对应一个独立 Thread，通过 ThreadManager 统一管理生命周期，通过 AgentControl 实现跨 Agent 编排和通信。

本篇分析围绕 `core/src/agent/`、`core/src/thread_manager.rs`、`core/src/codex_thread.rs` 三个核心模块展开，深入解析 Agent 类型体系、Thread 管理架构、多 Agent 编排策略的设计决策。

---

## 一、Agent 类型体系

### 1.1 内置角色定义

Codex 定义了三种内置 Agent 角色，通过 `role.rs` 中的 `built_in::configs()` 静态注册：

| 角色 | 用途 | 配置文件 |
|------|------|---------|
| `default` | 默认角色，无特殊配置 | 无 |
| `explorer` | 快速代码库探索，用于特定问题检索 | `explorer.toml` |
| `worker` | 执行具体开发任务（实现功能、修复 bug） | 无 |

源码位置：`core/src/agent/role.rs` `built_in` 模块

角色通过 `AgentRoleConfig` 结构体定义：

```rust
pub struct AgentRoleConfig {
    pub description: Option<String>,      // 给 LLM 看的角色说明
    pub config_file: Option<PathBuf>,     // 角色专属配置层
    pub nickname_candidates: Option<Vec<String>>, // 昵称候选列表
}
```

`description` 字段值得注意 -- 它不是给用户看的描述，而是直接注入到 spawn-agent 工具描述中，指导 LLM 在什么场景下选择这个角色。例如 explorer 的 description 明确说明了使用规则："你应该避免重复探索 explorer 已经覆盖的问题"、"鼓励并行 spawn 多个 explorer"。

### 1.2 用户自定义角色

除内置角色外，用户可以通过 config.toml 的 `[agents]` 段定义自己的角色：

```toml
[agents.my_custom_agent]
description = "Use for ..."
config_file = "my_agent.toml"
nickname_candidates = ["Alpha", "Beta"]
```

角色配置的加载遵循与主配置相同的分层机制（ConfigLayerStack），用户角色与内置角色合并在一个 `BTreeMap<String, AgentRoleConfig>` 中。当用户角色与内置角色同名时，用户角色优先。

源码位置：`core/src/config/agent_roles.rs`

### 1.3 角色配置层叠加

当角色指定了 `config_file` 时（如 explorer 指定了 `explorer.toml`），系统会将该配置文件作为高优先级层叠加到当前配置之上。这一过程在 `apply_role_to_config()` 中完成：

1. 加载角色配置文件的 TOML 内容
2. 计算保留策略：角色是否要覆盖当前 profile/model_provider
3. 将角色层以 `SessionFlags` 优先级插入配置栈
4. 重建配置对象

保留策略的设计体现了对"配置主权"的尊重：如果角色没有显式设置 `model_provider` 或 `profile`，父 Agent 的当前选择会被保留，避免子 Agent 静默回退到默认 provider。

### 1.4 explorer.toml 的设计

`explorer.toml` 目前是空文件，但 awaiter.toml（当前被注释掉，暂未启用）提供了更丰富的示例：设置了 `model_reasoning_effort = "low"` 和专门的 developer_instructions，指导 Agent 以保守、确定性的方式执行等待任务。这种"配置即行为"的设计模式，让角色不仅是标签，而是真正的行为模板。

---

## 二、Agent 注册表与命名系统

### 2.1 AgentRegistry

`AgentRegistry` 是多 Agent 系统的核心注册中心，负责跟踪当前活跃的所有 Agent：

```rust
struct AgentRegistry {
    active_agents: Mutex<ActiveAgents>,
    total_count: AtomicUsize,
}

struct ActiveAgents {
    agent_tree: HashMap<String, AgentMetadata>,  // path -> metadata
    used_agent_nicknames: HashSet<String>,
    nickname_reset_count: usize,
}
```

`agent_tree` 以 AgentPath 字符串为 key，存储每个 Agent 的元数据。这个 HashMap 同时承载了两个职责：
- 通过 path 快速查找 Agent
- 维护 Agent 树的拓扑结构（path 本身编码了父子关系）

`total_count` 使用原子计数器追踪已 spawn 的非 root Agent 数量，用于并发限制。

源码位置：`core/src/agent/registry.rs`

### 2.2 AgentMetadata

每个注册的 Agent 携带以下元数据：

```rust
struct AgentMetadata {
    agent_id: Option<ThreadId>,
    agent_path: Option<AgentPath>,
    agent_nickname: Option<String>,
    agent_role: Option<String>,
    last_task_message: Option<String>,
}
```

`agent_id` 在注册阶段可能为 None（先占位后提交），`agent_path` 遵循文件系统路径语义（如 `/root/worker1`），`agent_nickname` 是人类可读的名称，`last_task_message` 记录该 Agent 最后执行的任务摘要。

### 2.3 昵称系统

昵称系统是 Codex 多 Agent 的一个有趣设计。默认昵称从 `agent_names.txt` 中选取，这是一个包含 101 个历史科学家和哲学家名字的列表（从 Euclid 到 Jason）。

命名规则：
- 每个 nickname 在同一 session 内唯一
- 优先使用角色定义的 `nickname_candidates`，否则使用默认列表
- 当所有候选名字耗尽时，添加序号后缀（如 "Euler the 2nd"）
- 用户可以指定 preferred nickname 绕过随机选择

这个设计兼顾了可识别性（人类可以在日志中区分不同 Agent）和自动化（不需要人类参与命名）。

### 2.4 SpawnReservation 模式

Agent 的 spawn 过程采用了两阶段提交的 SpawnReservation 模式：

1. **预留阶段**：`reserve_spawn_slot()` 原子地增加计数器，预留 path 和 nickname
2. **提交阶段**：`commit()` 将实际 AgentMetadata 注册到 tree

如果 spawn 过程中途失败（如线程创建出错），`SpawnReservation` 的 `Drop` 实现会自动回滚预留的 slot 和 path。这避免了资源泄漏 -- 在并发 spawn 场景下尤为重要。

---

## 三、Thread 管理架构

### 3.1 核心数据结构

Thread 在 Codex 中代表一个独立的 Agent 会话。其层次结构如下：

```text
ThreadManager (入口)
  -> ThreadManagerState (共享状态)
     -> HashMap<ThreadId, Arc<CodexThread>> (线程注册表)
     -> AgentControl (多 Agent 控制面)
        -> AgentRegistry (Agent 注册中心)
```

**ThreadManager** 是面向调用者的公共接口，提供线程创建、恢复、分叉等操作。

**ThreadManagerState** 是内部共享状态，持有线程注册表和各种管理器实例（auth、models、skills、plugins、MCP 等）。它被 `Arc` 包裹，通过 `Weak` 引用传递给 `AgentControl`，避免循环引用。

**CodexThread** 是单个线程的完整表示，封装了 `Codex` 实例（Agent 循环引擎）、rollout 路径和文件监视注册。它是 Agent 与底层循环引擎之间的桥梁。

源码位置：`core/src/thread_manager.rs`、`core/src/codex_thread.rs`

### 3.2 线程创建流程

线程创建有三种模式：

| 模式 | 方法 | 初始历史 |
|------|------|---------|
| 新建 | `spawn_new_thread()` | `InitialHistory::New` |
| 恢复 | `resume_thread_from_rollout()` | 从 rollout 文件加载 |
| 分叉 | `fork_thread()` | 截取父线程历史的子集 |

所有模式最终汇聚到 `spawn_thread_with_source()`，该函数完成以下工作：

1. 注册 skills watcher
2. 调用 `Codex::spawn()` 创建 Agent 循环实例
3. 等待第一个事件（必须是 `SessionConfigured`）
4. 创建 `CodexThread` 并注册到 HashMap
5. 返回 `NewThread` 结构体

这个设计确保了线程创建的一致性 -- 不管是用户直接创建、恢复历史会话还是分叉，最终走的是同一条代码路径。

### 3.3 线程分叉（Fork）机制

分叉是多 Agent 系统中的关键能力。Codex 支持两种分叉快照模式：

**TruncateBeforeNthUserMessage(n)**：在第 n 个用户消息前截断。如果 n 超出范围且源线程正在执行中（mid-turn），则回退到截断当前活跃 turn 之前，丢弃未完成的部分。

**Interrupted**：模拟中断效果。如果快照在 turn 中间结束，追加 `<turn_aborted>` 标记；如果在 turn 边界，返回完整历史。

分叉时的历史过滤逻辑（`keep_forked_rollout_item()`）保留了 system/developer/user 消息和 assistant 的 FinalAnswer，但过滤掉 tool call、function call 等中间过程。这意味着子 Agent 获得的是一个"干净的"上下文快照，而不是原始的执行日志。

源码位置：`core/src/agent/control.rs` `spawn_forked_thread()`

### 3.4 线程恢复的递归重建

`resume_agent_from_rollout()` 不仅恢复单个线程，还会递归恢复其所有子 Agent。它通过 BFS 遍历 state DB 中记录的 thread-spawn 边，逐个恢复子线程：

```text
resume root thread
  -> BFS queue: [(root_id, depth)]
     -> for each child in state_db:
        -> resume child thread
        -> enqueue (child_id, child_depth)
```

这种设计使得恢复一个会话时，整个 Agent 树都会被重建，保持多 Agent 的完整上下文。

---

## 四、Agent 编排与通信

### 4.1 AgentControl：控制面板

`AgentControl` 是多 Agent 编排的核心控制面。每个 session 创建一个 `AgentControl` 实例，通过 `Weak<ThreadManagerState>` 引用回全局状态，同时持有 `Arc<AgentRegistry>` 的共享引用。

关键设计决策：使用 `Weak` 引用而非 `Arc`，是为了避免循环引用（ThreadManagerState -> CodexThread -> Session -> SessionServices -> ThreadManagerState）。如果 ThreadManager 被销毁，`upgrade()` 会返回错误，Agent 操作优雅降级。

`AgentControl` 提供的核心能力：

| 方法 | 功能 |
|------|------|
| `spawn_agent()` | 创建新 Agent 线程并提交初始任务 |
| `send_input()` | 向已有 Agent 发送新输入 |
| `send_inter_agent_communication()` | Agent 间消息传递 |
| `interrupt_agent()` | 中断 Agent 当前任务 |
| `shutdown_live_agent()` | 关闭 Agent（不标记持久状态） |
| `close_agent()` | 关闭 Agent 并递归关闭子 Agent |
| `subscribe_status()` | 订阅 Agent 状态变更 |
| `list_agents()` | 列出活跃 Agent |

源码位置：`core/src/agent/control.rs`

### 4.2 Mailbox：消息邮箱系统

`Mailbox` 是 Agent 间通信的基础设施，基于 tokio 的 unbounded channel 实现：

```rust
struct Mailbox {
    tx: mpsc::UnboundedSender<InterAgentCommunication>,
    next_seq: AtomicU64,
    seq_tx: watch::Sender<u64>,
}
```

每个 Agent 有自己的 Mailbox，其他 Agent 通过 `Mailbox::send()` 投递消息。`next_seq` 和 `seq_tx` 构成了一个轻量的序号通知机制 -- 外部可以通过 `subscribe()` 监听序号变更，从而知道有新消息到达。

`InterAgentCommunication` 结构定义了消息格式：

```rust
struct InterAgentCommunication {
    author: AgentPath,          // 发送者路径
    recipient: AgentPath,       // 接收者路径
    other_recipients: Vec<AgentPath>,  // 抄送
    content: String,            // 消息内容
    trigger_turn: bool,         // 是否触发新 turn
}
```

`trigger_turn` 字段区分了两种消息语义：纯通知（不触发 turn）和请求（触发 Agent 开始新 turn 处理消息）。这让子 Agent 可以向父 Agent 报告进度而不打断其工作流。

源码位置：`core/src/agent/mailbox.rs`

### 4.3 Agent 状态机

Agent 的生命周期状态通过 `AgentStatus` 枚举表示：

```text
PendingInit -> Running -> Completed(msg)
                     |-> Errored(msg)
                     |-> Interrupted -> Running (可恢复)
                     |-> Shutdown
```

状态转换由事件驱动（`agent_status_from_event()`）：`TurnStarted` 变为 Running，`TurnComplete` 变为 Completed，`TurnAborted` 根据原因变为 Interrupted 或 Errored，`ShutdownComplete` 变为 Shutdown。

`is_final()` 函数判定 Agent 是否进入终态：Completed、Errored、Shutdown 是终态；PendingInit、Running、Interrupted 不是终态。这个判定影响完成监视器的行为 -- 父 Agent 只在子 Agent 进入终态时收到通知。

源码位置：`core/src/agent/status.rs`、`protocol/src/protocol.rs`

### 4.4 完成监视器

`maybe_start_completion_watcher()` 为每个子 Agent 启动一个后台 tokio task，监听其状态变更。当子 Agent 进入终态时：

- 在 MultiAgentV2 模式下：通过 `InterAgentCommunication` 向父 Agent 发送通知
- 在旧模式下：通过 `inject_user_message_without_turn()` 向父 Agent 注入通知消息

两种模式的差异反映了系统的演进方向：V2 使用结构化的进程间通信，旧模式使用消息注入这种侵入式方式。

### 4.5 并发控制

Codex 通过多层机制控制 Agent 并发：

**数量限制**：`config.agent_max_threads` 限制单个 session 的最大并发 Agent 数。`try_increment_spawned()` 使用 CAS 循环实现无锁的并发计数，确保在多个 Agent 同时 spawn 时不会超出限制。

**深度限制**：`config.agent_max_depth` 限制 Agent 树的最大深度。超出深度的 Agent 会被禁用 `SpawnCsv` 和 `Collab` 等 feature，防止无限递归。

**路径唯一性**：`reserve_agent_path()` 确保同一 AgentPath 不会被两个 Agent 同时占用，避免命名冲突。

### 4.6 Agent 树的持久化

Agent 树的父子关系通过 state DB 持久化。每次 spawn 子 Agent 时，调用 `upsert_thread_spawn_edge()` 记录一条从父到子的边，状态为 `Open`。关闭 Agent 时，状态变为 `Closed`。

恢复会话时，通过 `list_thread_spawn_children_with_status()` 读取持久化的边，重建 Agent 树。这确保了会话恢复的完整性。

`shutdown_agent_tree()` 关闭 Agent 时会递归关闭所有活跃后代，使用 BFS 遍历内存中的 Agent 树，确保资源完全释放。

---

## 五、AgentPath：树形寻址系统

### 5.1 路径语义

`AgentPath` 使用类文件系统的路径语法标识 Agent 在树中的位置：

- `/root` - 根 Agent（主线程）
- `/root/worker1` - 直接子 Agent
- `/root/worker1/sub1` - 更深层嵌套

路径的父子关系由路径字符串天然编码：`/root` 是 `/root/worker1` 的父路径。这让树遍历和前缀匹配都可以通过简单的字符串操作完成。

### 5.2 路径解析

`resolve_agent_reference()` 支持相对路径解析。子 Agent 可以通过相对引用（如 `../sibling`）定位到兄弟 Agent，系统基于当前 Agent 的路径进行解析。这类似于文件系统的相对路径解析。

### 5.3 前缀过滤

`list_agents()` 支持按路径前缀过滤。`agent_matches_prefix()` 的实现考虑了精确匹配和前缀匹配（确保前缀后跟 `/`），这让用户可以列出某个 Agent 子树下的所有 Agent。

源码位置：`protocol/src/agent_path.rs`

---

## 六、SessionSource：来源追踪

### 6.1 来源类型

`SessionSource` 枚举区分了线程的不同创建来源：

```rust
enum SessionSource {
    Cli,                                    // CLI 启动
    VSCode,                                 // VS Code 扩展
    Exec,                                   // exec 模式
    Mcp,                                    // MCP 服务
    Custom(String),                         // 自定义来源
    SubAgent(SubAgentSource),               // 子 Agent
    Unknown,
}
```

`SubAgentSource` 进一步细分：

```rust
enum SubAgentSource {
    Review,                                 // 代码审查
    Compact,                                // 上下文压缩
    ThreadSpawn {                           // 主动 spawn
        parent_thread_id: ThreadId,
        depth: i32,
        agent_path: Option<AgentPath>,
        agent_nickname: Option<String>,
        agent_role: Option<String>,
    },
}
```

来源信息贯穿线程的整个生命周期，影响：
- 并发限制的计算（depth）
- 功能开关的判定（深度过大时禁用某些 feature）
- 分析事件的报告
- Agent 树的重建

---

## 七、设计分析

### 7.1 两阶段提交保障一致性

`SpawnReservation` 的两阶段提交是系统中最精细的设计之一。在高并发 spawn 场景下，如果只是简单地先 spawn 再注册，中间任何失败都会导致 slot 泄漏。通过 RAII 模式（Drop 自动回滚），即使 spawn 过程中发生 panic，预留的资源也会被正确释放。

### 7.2 Weak 引用打破循环

`AgentControl` 持有 `Weak<ThreadManagerState>` 而非 `Arc`，这是一个关键的架构决策。在多层嵌套的 Agent 树中，如果每个子 Agent 都强引用 ThreadManagerState，当用户尝试关闭会话时，循环引用会阻止资源释放。Weak 引用使得生命周期管理变得清晰：ThreadManagerState 的生命周期由 ThreadManager 控制，AgentControl 只是一个"观察者"。

### 7.3 配置主权保留

角色配置叠加时的保留策略体现了对调用者意图的尊重。默认情况下，子 Agent 继承父 Agent 的 model_provider 和 profile，只有角色显式覆盖时才改变。这避免了"spawn 一个 worker，但它静默使用了不同的模型"这种令人困惑的情况。

### 7.4 分叉历史的"清洁化"处理

分叉时过滤掉 tool call、function call 等中间过程，只保留最终答案，这是一个值得思考的设计决策。好处是子 Agent 获得了更简洁的上下文，减少了 token 消耗和干扰。代价是丢失了推理过程的细节。对于"继续上一轮工作"的场景，这种取舍是合理的；对于"调试上一轮为什么出错"的场景，可能需要访问完整的历史。

### 7.5 与 Claude Code 子代理系统的对比

| 维度 | Codex CLI | Claude Code |
|------|-----------|-------------|
| Agent 模型 | Thread = Agent，每个 Agent 是独立线程 | SubAgent 是函数调用内的并发任务 |
| 生命周期 | 显式管理（spawn/resume/shutdown） | 隐式管理（任务完成后自动结束） |
| 通信方式 | Mailbox + InterAgentCommunication | 通过 Prompt 文本注入结果 |
| 寻址 | 树形路径（/root/worker1） | 无显式寻址 |
| 并发控制 | 原子计数器 + 深度限制 | 信号量限制并发数 |
| 状态持久化 | state DB 记录 spawn 边 | 无持久化 |
| 恢复能力 | 支持从 rollout 恢复完整 Agent 树 | 不支持恢复 |
| 配置隔离 | 每个子 Agent 独立 Config | 继承父 Agent 配置 |

Codex 的多 Agent 系统更接近传统操作系统中的进程模型：每个 Agent 是独立的"进程"，有自己的配置空间、状态、邮箱和生命周期。Claude Code 的子代理更接近线程池中的工作线程：轻量、隐式管理、通过返回值通信。

这种差异源于不同的使用场景假设：Codex 设想的是长时间运行的开发会话，需要 Agent 树的持久化和恢复；Claude Code 设想的是短生命周期的交互，子代理只是临时助手。

### 7.6 Apps 模块：轻量的扩展点

`core/src/apps/` 模块相对简单，主要功能是将外部 App（Connector）渲染为系统提示中的一部分，指导 LLM 在合适的场景触发 App。App 本质上是 MCP 工具集的封装，通过 `tool_search` 懒加载。这个模块的职责非常单一 -- 生成提示文本，不涉及 Agent 管理逻辑。

---

## 八、关键源码索引

| 文件 | 职责 |
|------|------|
| `core/src/agent/mod.rs` | Agent 模块导出 |
| `core/src/agent/role.rs` | 角色定义、配置叠加、工具描述生成 |
| `core/src/agent/registry.rs` | Agent 注册中心、spawn 预留、命名管理 |
| `core/src/agent/control.rs` | 多 Agent 控制面、spawn/interrupt/close 编排 |
| `core/src/agent/mailbox.rs` | Agent 间消息邮箱 |
| `core/src/agent/status.rs` | Agent 状态转换和终态判定 |
| `core/src/agent/agent_resolver.rs` | Agent 目标解析（线程 ID 或路径） |
| `core/src/agent/builtins/*.toml` | 内置角色配置文件 |
| `core/src/agent/agent_names.txt` | 默认 Agent 昵称池 |
| `core/src/codex_thread.rs` | Thread 数据结构和操作接口 |
| `core/src/thread_manager.rs` | Thread 生命周期管理（创建/恢复/分叉/关闭） |
| `core/src/config/agent_roles.rs` | 角色配置加载和验证 |
| `core/src/config/mod.rs` | AgentRoleConfig 定义 |
| `core/src/apps/render.rs` | Apps 提示渲染 |
| `protocol/src/agent_path.rs` | AgentPath 树形寻址 |
| `protocol/src/protocol.rs` | AgentStatus、SessionSource、InterAgentCommunication 定义 |
