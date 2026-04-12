# Agent 循环系统深度分析

> 核心文件: `internal/llm/agent/agent.go` (758行)、`tools.go`、`mcp-tools.go`、`agent-tool.go`
> 辅助文件: `internal/llm/prompt/`、`internal/llm/provider/`、`internal/pubsub/`

---

## 1. Agent 核心架构

### 1.1 结构体设计与组合哲学

```go
type agent struct {
    *pubsub.Broker[AgentEvent]     // 嵌入泛型事件总线
    sessions       session.Service
    messages       message.Service
    tools          []tools.BaseTool
    provider       provider.Provider         // 主 LLM Provider
    titleProvider  provider.Provider         // 标题生成（独立模型/Provider）
    summarizeProvider provider.Provider      // 摘要生成（独立模型/Provider）
    activeRequests sync.Map                  // 并发安全的请求追踪表
}
```

三个设计决策值得分析：

**嵌入 Broker 而非持有引用**。`*pubsub.Broker[AgentEvent]` 通过 Go 的 embedding 语法直接成为 agent 的匿名字段，agent 自动获得 `Publish` 和 `Subscribe` 方法。外部通过 `Service` 接口只能看到 `Run`、`Cancel` 等业务方法，看不到 `Publish` -- 这是因为 `Service` 接口继承了 `pubsub.Subscriber[AgentEvent]`（只有 `Subscribe`），而非 `pubsub.Publisher[AgentEvent]`。发布能力被限制在 agent 包内部，实现了**最小权限原则**。

**三个独立 Provider**。主 Provider、titleProvider、summarizeProvider 分别对应不同角色。标题生成和摘要压缩不需要与用户交互，也不需要工具调用，用轻量模型即可完成。将它们拆成独立 Provider 的好处是：各角色的模型、token 预算、配置完全独立，切换主模型不会影响标题/摘要的模型选择。

**sync.Map 而非 map + mutex**。`activeRequests` 的读写模式是典型的"读多写少" -- 每次流式 delta 事件到来时 TUI 都会查询 `IsBusy`，而写入只在 Run/Cancel 时发生。`sync.Map` 针对这种场景做了优化（内部读写分离），比 `map + sync.RWMutex` 更高效。

### 1.2 接口隔离

```go
type Service interface {
    pubsub.Subscriber[AgentEvent]
    Model() models.Model
    Run(ctx context.Context, sessionID string, content string, attachments ...message.Attachment) (<-chan AgentEvent, error)
    Cancel(sessionID string)
    IsSessionBusy(sessionID string) bool
    IsBusy() bool
    Update(agentName config.AgentName, modelID models.ModelID) (models.Model, error)
    Summarize(ctx context.Context, sessionID string) error
}
```

`Service` 接口暴露了 agent 的全部能力但隐藏了实现细节。注意到 `Run` 返回 `<-chan AgentEvent`（只读通道），调用者只能消费事件不能写入。这种类型层面的约束消除了"外部误写入事件通道"的可能性。

---

## 2. 多 Agent 角色设计

### 2.1 四种角色及其职责

| 角色 | 常量 | 触发方式 | 工具集 | 独立 Provider |
|------|------|---------|--------|--------------|
| Coder | `AgentCoder` | 用户消息触发 | 全量工具（11+ 内置 + MCP） | 主 provider |
| Title | `AgentTitle` | 首条消息时自动触发 | 无工具 | titleProvider |
| Task | `AgentTask` | Coder 调用 AgentTool 时 | 只读工具（Glob/Grep/Ls/Sourcegraph/View） | 临时创建 |
| Summarizer | `AgentSummarizer` | 手动/自动触发 | 无工具 | summarizeProvider |

### 2.2 角色分工的设计意图

**Coder** 是唯一与用户直接交互的角色。它拥有全部工具，可以修改文件、执行命令、创建子 Agent。只有 Coder Agent 会创建 titleProvider 和 summarizeProvider -- 因为只有 Coder 管理的会话才需要标题和摘要。

**Title** 的设计体现了"关注点分离"。标题生成是一个低延迟、低成本的操作（输入一条消息、输出 50 字符），不需要工具也不需要上下文。将其分离为独立角色意味着：即使主模型是 Claude Opus，标题生成可以用 Haiku，节省大量费用。

**Task** 角色通过 `agentTool` 实现，是 Coder 的"只读探针"。它的工具集只有 Glob/Grep/Ls/Sourcegraph/View 五个只读工具，不能执行 Bash、不能编辑文件。这种限制是刻意为之的：Task Agent 的输出不直接面向用户（Coder 会转述），给它写入能力既增加风险又无必要。

**Summarizer** 的定位是"上下文压缩器"。它接收完整的对话历史，输出一段结构化摘要。不配备工具是因为摘要任务纯粹是信息压缩，不需要搜索或执行。

### 2.3 AgentTool：嵌套 Agent 模式

`agent-tool.go` 实现了一个特殊的工具 `agent`，它内部会创建一个完整的 Task Agent 来执行子任务：

```go
func (b *agentTool) Run(ctx context.Context, call tools.ToolCall) (tools.ToolResponse, error) {
    agent, _ := NewAgent(config.AgentTask, b.sessions, b.messages, TaskAgentTools(b.lspClients))
    session, _ := b.sessions.CreateTaskSession(ctx, call.ID, sessionID, "New Agent Session")
    done, _ := agent.Run(ctx, session.ID, params.Prompt)
    result := <-done  // 阻塞等待子 Agent 完成
    // 将子 Agent 的费用累加到父 Session
    parentSession.Cost += updatedSession.Cost
}
```

这是一个**同步嵌套调用** -- Coder 的工具执行 goroutine 会阻塞在 `<-done` 上，直到 Task Agent 完成整个 ReAct 循环。这意味着 Task Agent 的所有中间步骤（搜索文件、读取内容等）对用户不可见，用户只能看到最终结果。这是"信息隐藏"的设计选择：避免子 Agent 的探索过程污染主对话界面。

费用归集到父 Session 是一个务实的设计 -- 用户在总费用中能看到子 Agent 的消耗，不会产生"费用去哪了"的困惑。

---

## 3. Agent 核心循环：Run 方法

### 3.1 整体流程

```mermaid
flowchart TD
    A[Run 入口] --> B{IsSessionBusy?}
    B -->|是| Z[返回 ErrSessionBusy]
    B -->|否| C[创建 genCtx + cancel]
    C --> D[activeRequests.Store]
    D --> E[启动 goroutine 执行 processGeneration]

    E --> F[列出历史消息 msgs]
    F --> G{消息为空?}
    G -->|是| H[异步 go generateTitle]
    G -->|否| I[获取 Session]
    H --> I

    I --> J{SummaryMessageID 非空?}
    J -->|是| K["截断历史: msgs = msgs[summaryIdx:]"]
    J -->|否| L[跳过截断]
    K --> M[将摘要消息角色改为 User]
    L --> M
    M --> N[创建 UserMessage 并追加到 msgHistory]

    N --> O[ReAct 循环入口]
    O --> P{ctx.Done?}
    P -->|是| Q[返回 ErrRequestCancelled]
    P -->|否| R[streamAndHandleEvents]

    R --> S[provider.StreamResponse 产生事件流]
    S --> T[processEvent 逐个处理]
    T --> U{FinishReason?}

    U -->|ToolUse| V[遍历 ToolCalls 执行 tool.Run]
    V --> W[创建 Tool Role Message]
    W --> X[msgHistory += assistantMsg + toolMsg]
    X --> O

    U -->|EndTurn/其他| Y[返回 Response Event]

    Y --> AA[activeRequests.Delete]
    AA --> AB[Publish + events chan 发送 + close]
```

### 3.2 Run 方法的关键设计

Run 方法本身很薄 -- 它只做三件事：忙闲检查、创建可取消上下文、启动 goroutine。核心逻辑全部在 `processGeneration` 中。

```go
func (a *agent) Run(ctx context.Context, sessionID string, content string, attachments ...message.Attachment) (<-chan AgentEvent, error) {
    if a.IsSessionBusy(sessionID) {
        return nil, ErrSessionBusy
    }
    genCtx, cancel := context.WithCancel(ctx)
    a.activeRequests.Store(sessionID, cancel)
    go func() {
        result := a.processGeneration(genCtx, sessionID, content, attachmentParts)
        a.activeRequests.Delete(sessionID)
        cancel()
        a.Publish(pubsub.CreatedEvent, result)
        events <- result
        close(events)
    }()
    return events, nil
}
```

defer 块的执行顺序值得注意：`Publish` 先于 `events <- result`。这确保 pubsub 订阅者（通常是 TUI）先收到通知，然后直接通过 channel 消费事件的调用者也收到结果。`close(events)` 放在最后，保证所有消费者都能读到最终事件后才关闭通道。

### 3.3 processGeneration：ReAct 循环的核心

`processGeneration` 实现了经典的 ReAct（Reasoning + Acting）循环：

```go
for {
    // 每轮迭代前检查取消
    select {
    case <-ctx.Done():
        return a.err(ctx.Err())
    default:
    }

    agentMessage, toolResults, err := a.streamAndHandleEvents(ctx, sessionID, msgHistory)
    if err != nil { /* 错误处理 */ }

    if agentMessage.FinishReason() == message.FinishReasonToolUse && toolResults != nil {
        msgHistory = append(msgHistory, agentMessage, *toolResults)
        continue  // 进入下一轮迭代
    }

    // FinishReason 不是 ToolUse，循环结束
    return AgentEvent{Type: AgentEventTypeResponse, Message: agentMessage, Done: true}
}
```

循环的退出条件只有两个：`FinishReason` 不是 `ToolUse`（正常结束），或 context 被取消。`msgHistory` 通过 `append` 不断增长，每轮迭代将 assistant 的回复和工具结果追加进去，作为下一轮迭代的输入。这是最朴素的 ReAct 实现 -- 没有最大迭代次数限制，没有 token 预算管理，循环终止完全依赖 LLM 的判断。

---

## 4. 事件驱动模型

### 4.1 两层事件系统

OpenCode 的事件系统分为两层：

**Provider 层事件**（`provider.ProviderEvent`）-- 从 LLM API 流式响应中提取的原子事件：

| 事件类型 | 含义 | 触发时机 |
|---------|------|---------|
| `EventContentStart` | 文本内容开始 | 新的 text block 开始 |
| `EventContentDelta` | 文本增量 | 每个 token 到来 |
| `EventThinkingDelta` | 思考增量 | 模型 extended thinking |
| `EventToolUseStart` | 工具调用开始 | tool_use block 开始 |
| `EventToolUseDelta` | 工具参数增量 | JSON 输入流式到达 |
| `EventToolUseStop` | 工具调用结束 | tool_use block 结束 |
| `EventContentStop` | 文本内容结束 | text block 结束 |
| `EventComplete` | 响应完成 | 整个响应结束 |
| `EventError` | 错误 | API 错误或重试耗尽 |

**Agent 层事件**（`AgentEvent`）-- 面向 TUI 和调用者的高层事件：

```go
type AgentEventType string
const (
    AgentEventTypeError     AgentEventType = "error"
    AgentEventTypeResponse  AgentEventType = "response"
    AgentEventTypeSummarize AgentEventType = "summarize"
)

type AgentEvent struct {
    Type      AgentEventType
    Message   message.Message
    Error     error
    SessionID string
    Progress  string
    Done      bool
}
```

Agent 层只有 3 种事件类型，与 Provider 层的 9 种形成鲜明对比。这种"窄接口"设计是有意为之的：TUI 不需要知道 LLM 正在输出 thinking 还是 text，它只需要知道"Agent 正在工作"（通过 pubsub 订阅实时消息更新）和"Agent 完成了"（通过 `AgentEventTypeResponse`）。

### 4.2 事件流与消息持久化的关系

`processEvent` 方法是两层事件之间的桥梁。每个 Provider 事件都会触发一次消息更新：

```go
case provider.EventContentDelta:
    assistantMsg.AppendContent(event.Content)
    return a.messages.Update(ctx, *assistantMsg)  // 每个 delta 都持久化
case provider.EventToolUseStart:
    assistantMsg.AddToolCall(*event.ToolCall)
    return a.messages.Update(ctx, *assistantMsg)   // 工具调用开始就持久化
```

每个 token 级别的 delta 都会触发一次数据库写入。这在性能上看起来是浪费的，但带来了一个关键好处：**崩溃安全**。如果进程在任何时刻崩溃，已经生成的 token 都已持久化在消息存储中，用户重新启动后不会丢失。对于 CLI 工具来说，这是比性能更重要的用户体验属性。

TUI 通过 pubsub 订阅实时感知消息更新。当 `messages.Update` 被调用时，TUI 层的消息订阅者会收到通知，从而实时渲染流式输出。这就形成了一条完整的链路：LLM API 流式响应 -> Provider 事件 -> Agent 持久化 + 发布 -> TUI 订阅更新。

### 4.3 pubsub.Broker 的设计

```go
type Broker[T any] struct {
    subs      map[chan Event[T]]struct{}
    mu        sync.RWMutex
    done      chan struct{}
    subCount  int
    maxEvents int
}
```

Broker 的 `Publish` 方法有一个重要的非阻塞设计：

```go
for _, sub := range subscribers {
    select {
    case sub <- event:    // 快速订阅者正常接收
    default:              // 慢订阅者直接丢弃
    }
}
```

`default` 分支意味着如果订阅者的 channel 缓冲区已满（大小为 64），事件会被静默丢弃。在 CLI 场景中，TUI 渲染速度可能跟不上 LLM token 产出速度，丢弃中间的 delta 事件不会丢失最终结果 -- 最终状态由 `Done: true` 的事件保证。

`Subscribe` 方法接受一个 `context.Context`，当 context 取消时自动清理订阅者。这避免了 TUI 关闭后订阅者泄漏的问题。

---

## 5. 对话摘要机制

### 5.1 Summarize 方法流程

```mermaid
flowchart TD
    A[Summarize 入口] --> B{summarizeProvider 可用?}
    B -->|否| Z[返回错误]
    B -->|是| C{IsSessionBusy?}
    C -->|是| Z
    C -->|否| D[创建 summarizeCtx + cancel]
    D --> E[activeRequests.Store sessionID-summarize]
    E --> F[启动 goroutine]

    F --> G[Publish: Starting summarization]
    G --> H[List 全部消息]
    H --> I{消息为空?}
    I -->|是| J[Publish Error + return]
    I -->|否| K[Publish: Analyzing conversation]

    K --> L[构建摘要提示词]
    L --> M[追加 promptMsg 到消息末尾]
    M --> N[summarizeProvider.SendMessages]
    N --> O{摘要为空?}
    O -->|是| P[Publish Error + return]
    O -->|否| Q[创建摘要消息 Role:Assistant]

    Q --> R[保存 SummaryMessageID 到 Session]
    R --> S[更新费用统计]
    S --> T[Publish: Summary complete]

    style Z fill:#ffebee
    style T fill:#e8f5e9
```

### 5.2 摘要消息的角色转换

摘要机制的精妙之处在于后续使用摘要时的角色转换逻辑：

```go
// processGeneration 中读取历史消息后
if session.SummaryMessageID != "" {
    summaryMsgIndex := -1
    for i, msg := range msgs {
        if msg.ID == session.SummaryMessageID {
            summaryMsgIndex = i
            break
        }
    }
    if summaryMsgIndex != -1 {
        msgs = msgs[summaryMsgIndex:]     // 截断到摘要消息
        msgs[0].Role = message.User        // 将摘要消息角色改为 User
    }
}
```

这个设计背后的考量：摘要消息原本是 Assistant 角色创建的，但在后续对话中，如果保留 Assistant 角色，LLM 会把它当作"自己之前的回复"来理解。改为 User 角色后，摘要变成了"用户提供的上下文"，LLM 会以"这是一个上下文说明"的方式来处理。这避免了 LLM 试图与自己的历史回复保持一致性的倾向，让摘要真正发挥"信息注入"的作用。

截断策略是"硬截断" -- 摘要消息之前的所有消息直接丢弃。这简单可靠，不需要维护复杂的消息选择逻辑。代价是丢失了摘要之前的精确对话细节。

### 5.3 摘要的并发安全

摘要请求使用 `sessionID + "-summarize"` 作为 `activeRequests` 的 key，与普通请求的 `sessionID` key 互不冲突。`Cancel` 方法会同时尝试取消两种请求：

```go
func (a *agent) Cancel(sessionID string) {
    a.activeRequests.LoadAndDelete(sessionID)             // 取消普通请求
    a.activeRequests.LoadAndDelete(sessionID + "-summarize")  // 取消摘要请求
}
```

`LoadAndDelete` 是原子操作，保证"取消 + 清理"在一次调用中完成，避免了 TOCTOU 竞态。

### 5.4 AutoCompact 配置

Config 中存在 `AutoCompact bool` 字段，暗示项目计划支持自动触发摘要（当 token 接近上下文窗口上限时）。但在当前的 Agent 代码中，`Summarize` 只能手动调用，`AutoCompact` 配置尚未被使用。这说明自动摘要是一个计划中但未完成的功能。

---

## 6. 工具调用流程

### 6.1 从 LLM 响应到工具执行的完整链路

```mermaid
sequenceDiagram
    participant Prov as Provider (LLM API)
    participant Agent as Agent.streamAndHandleEvents
    participant Msg as Message Store
    participant Tool as Tool Implementation

    Prov->>Agent: EventToolUseStart (id, name)
    Agent->>Msg: AddToolCall + Update

    Prov->>Agent: EventToolUseDelta (partial JSON)
    Note over Agent: 当前忽略 delta 更新（注释掉）

    Prov->>Agent: EventToolUseStop (id)
    Agent->>Msg: FinishToolCall + Update

    Prov->>Agent: EventComplete (finishReason=tool_use)
    Agent->>Msg: SetToolCalls + AddFinish + TrackUsage

    Note over Agent: 开始执行工具
    Agent->>Agent: 遍历 assistantMsg.ToolCalls()
    Agent->>Agent: 查找匹配的 tool（按名称匹配）

    Agent->>Tool: tool.Run(ctx, ToolCall{ID, Name, Input})
    Tool-->>Agent: ToolResponse{Content, IsError}

    Agent->>Msg: 创建 Tool Role Message (包含所有 ToolResult)
```

### 6.2 工具匹配与容错

```go
var tool tools.BaseTool
for _, availableTool := range a.tools {
    if availableTool.Info().Name == toolCall.Name {
        tool = availableTool
        break
    }
}

if tool == nil {
    toolResults[i] = message.ToolResult{
        ToolCallID: toolCall.ID,
        Content:    fmt.Sprintf("Tool not found: %s", toolCall.Name),
        IsError:    true,
    }
    continue  // 不 break，继续处理后续工具调用
}
```

工具匹配采用精确名称匹配。当 LLM 返回了不存在的工具名称时（幻觉场景），不会 panic 或中断循环，而是将错误作为 ToolResult 返回给 LLM。LLM 收到 "Tool not found" 后通常会自行纠正。注意这里用的是 `continue` 而非 `break` -- 即使某个工具名匹配失败，后续的工具调用仍然会继续执行。

源码中有一段被注释掉的 "Monkey patch for Copilot Sonnet-4 tool repetition obfuscation"：

```go
// if strings.HasPrefix(toolCall.Name, availableTool.Info().Name) &&
//     strings.HasPrefix(toolCall.Name, availableTool.Info().Name+availableTool.Info().Name) {
//     tool = availableTool
//     break
// }
```

这暗示 Copilot Sonnet-4 模型在某些情况下会重复工具名称（例如 `bashbash` 而非 `bash`）。开发团队遇到过这个问题，但最终选择不启用这个 workaround -- 可能是因为模糊匹配引入的风险（误匹配其他工具）大于收益。

### 6.3 权限拒绝的级联取消

```go
if errors.Is(toolErr, permission.ErrorPermissionDenied) {
    // 当前工具标记为拒绝
    toolResults[i] = message.ToolResult{ToolCallID: toolCall.ID, Content: "Permission denied", IsError: true}
    // 后续所有工具全部标记为取消
    for j := i + 1; j < len(toolCalls); j++ {
        toolResults[j] = message.ToolResult{
            ToolCallID: toolCalls[j].ID,
            Content:    "Tool execution canceled by user",
            IsError:    true,
        }
    }
    a.finishMessage(ctx, &assistantMsg, message.FinishReasonPermissionDenied)
    break
}
```

当用户拒绝一个工具调用时，LLM 在同一响应中请求的所有后续工具调用也被取消。设计理由：LLM 通常在同一响应中批量请求多个相互关联的工具。如果其中一个被拒绝，后续工具可能依赖前一个的结果，执行它们可能导致错误或不可预期行为。级联取消是最安全的策略。

### 6.4 Coder 与 Task 的工具集差异

**CoderAgentTools**（11+ 内置 + MCP 动态工具）：

| 工具 | 能力 | 需要权限 |
|------|------|---------|
| Bash | 执行 shell 命令 | 是 |
| Edit | 编辑文件（LSP 辅助） | 是 |
| Patch | 应用 patch | 是 |
| Write | 写入新文件 | 是 |
| Fetch | HTTP 请求 | 是 |
| Glob | 文件名模式搜索 | 否 |
| Grep | 内容搜索 | 否 |
| Ls | 目录列表 | 否 |
| View | 查看文件（LSP 辅助） | 否 |
| Sourcegraph | 代码搜索 | 否 |
| Diagnostics | LSP 诊断信息 | 否 |
| Agent | 创建子 Agent | 否 |
| MCP 工具 | 外部工具（动态） | 是 |

**TaskAgentTools**（5 个只读工具）：

Glob、Grep、Ls、Sourcegraph、View。没有 Bash、Edit、Patch、Write。Task Agent 是纯粹的"只读探针"，只能搜索和查看，不能修改。

### 6.5 MCP 工具的动态加载

```go
func GetMcpTools(ctx context.Context, permissions permission.Service) []tools.BaseTool {
    if len(mcpTools) > 0 {
        return mcpTools  // 缓存已加载的工具
    }
    for name, m := range config.Get().MCPServers {
        switch m.Type {
        case config.MCPStdio:
            c, _ := client.NewStdioMCPClient(m.Command, m.Env, m.Args...)
            mcpTools = append(mcpTools, getTools(ctx, name, m, permissions, c)...)
        case config.MCPSse:
            c, _ := client.NewSSEMCPClient(m.URL, client.WithHeaders(m.Headers))
            mcpTools = append(mcpTools, getTools(ctx, name, m, permissions, c)...)
        }
    }
    return mcpTools
}
```

MCP 工具在首次调用时加载，之后通过包级变量 `mcpTools` 缓存。这带来一个隐患：如果 MCP Server 在运行期间新增了工具，OpenCode 不会感知到变化，需要重启才能生效。不过这个选择在 CLI 场景中是合理的 -- 用户通常不会在会话中途修改 MCP 配置。

MCP 工具的名称会加上前缀 `{mcpName}_{toolName}` 以避免不同 MCP Server 之间的工具名冲突。

---

## 7. 取消与并发控制

### 7.1 三层取消检查

OpenCode 在 Agent 循环中设置了三层取消防线：

**第一层：循环入口**。`processGeneration` 的 `for` 循环在每轮迭代开始时检查 `ctx.Done()`：

```go
for {
    select {
    case <-ctx.Done():
        return a.err(ctx.Err())
    default:
    }
    // ... 执行迭代
}
```

**第二层：流式处理**。`streamAndHandleEvents` 在处理每个 Provider 事件时检查 context：

```go
func (a *agent) processEvent(ctx context.Context, ...) error {
    select {
    case <-ctx.Done():
        return ctx.Err()
    default:
    }
    // ... 处理事件
}
```

同时在事件循环中也检查：

```go
for event := range eventChan {
    a.processEvent(ctx, sessionID, &assistantMsg, event)
    if ctx.Err() != nil {
        a.finishMessage(context.Background(), &assistantMsg, message.FinishReasonCanceled)
        return assistantMsg, nil, ctx.Err()
    }
}
```

**第三层：工具执行**。工具执行循环在每个工具调用前检查 context：

```go
for i, toolCall := range toolCalls {
    select {
    case <-ctx.Done():
        // 将所有剩余工具标记为 canceled
        for j := i; j < len(toolCalls); j++ {
            toolResults[j] = message.ToolResult{Content: "Tool execution canceled by user", IsError: true}
        }
        goto out
    default:
        // 继续执行
    }
}
```

三层防线的存在是因为取消信号可以在任何时候到来。第一层确保不会开始新一轮 LLM 调用；第二层确保流式响应被及时终止；第三层确保不会开始新的工具执行。最坏情况下（取消信号在工具执行中间到来），正在运行的工具会执行完毕，但后续工具会被取消。

### 7.2 Cancel 的原子性

```go
func (a *agent) Cancel(sessionID string) {
    if cancelFunc, exists := a.activeRequests.LoadAndDelete(sessionID); exists {
        if cancel, ok := cancelFunc.(context.CancelFunc); ok {
            cancel()
        }
    }
    if cancelFunc, exists := a.activeRequests.LoadAndDelete(sessionID + "-summarize"); exists {
        if cancel, ok := cancelFunc.(context.CancelFunc); ok {
            cancel()
        }
    }
}
```

`LoadAndDelete` 是 `sync.Map` 的原子操作，它在一个调用中完成"读取 + 删除"。这避免了以下竞态条件：

- 如果先 `Load` 再 `Delete`，两次调用之间另一个 goroutine 可能已经 Store 了一个新的 cancel -- 删除它会导致新的请求无法被取消
- `LoadAndDelete` 保证只删除"当前存在的"那个 cancel，新的 Store 不受影响

### 7.3 panic 恢复

```go
go func() {
    defer logging.RecoverPanic("agent.Run", func() {
        events <- a.err(fmt.Errorf("panic while running the agent"))
    })
    // ... 主逻辑
}()
```

每个启动的 goroutine 都有 panic 恢复机制。恢复后不会静默失败 -- 会将错误作为 `AgentEvent` 发送到 events channel，确保调用者（TUI）能感知到异常并显示给用户。

---

## 8. 系统提示词设计

### 8.1 提示词架构

```mermaid
flowchart TD
    A[GetAgentPrompt] --> B{AgentName?}
    B -->|Coder| C[CoderPrompt]
    B -->|Title| D[TitlePrompt]
    B -->|Task| E[TaskPrompt]
    B -->|Summarizer| F[SummarizerPrompt]

    C --> G{Provider 类型?}
    G -->|Anthropic| H[baseAnthropicCoderPrompt]
    G -->|OpenAI| I[baseOpenAICoderPrompt]
    G -->|其他| H

    H --> J[+ getEnvironmentInfo]
    I --> J
    J --> K[+ lspInformation]
    K --> L{Coder or Task?}
    L -->|是| M[+ getContextFromPaths]
    L -->|否| N[返回完整提示词]
    M --> N
```

### 8.2 Coder 提示词的 Provider 差异

OpenCode 为 Anthropic 和 OpenAI 准备了不同的基础提示词，这是对"不同模型有不同的指令遵循特性"的务实应对：

**Anthropic 版**特点：
- 强调 "OpenCode" 品牌身份
- 包含 Memory 机制（OpenCode.md 文件）
- 详细的 Tone/Style 指导（少于 4 行输出、不要 preamble/postamble）
- 多个 few-shot 示例演示期望的简洁程度
- "NEVER commit changes unless explicitly asked" -- 显式约束

**OpenAI 版**特点：
- 强调 "built by OpenAI" -- 针对特定 API 的措辞
- 更长的 CODING GUIDELINES 和完成检查清单
- 明确说明 "You are a deployed coding agent"
- 包含更多关于 git 操作的指令

两者共享通过 `getEnvironmentInfo()` 注入的运行时上下文：工作目录、git 状态、平台、日期、目录列表。

### 8.3 环境信息注入

```go
func getEnvironmentInfo() string {
    cwd := config.WorkingDirectory()
    isGit := isGitRepo(cwd)
    platform := runtime.GOOS
    date := time.Now().Format("1/2/2006")
    ls := tools.NewLsTool()
    r, _ := ls.Run(context.Background(), tools.ToolCall{Input: `{"path":"."}`})
    // 返回 cwd, isGit, platform, date, ls output
}
```

这里在系统提示词构建阶段就执行了 `ls` 工具，将当前目录的文件列表作为环境信息注入。这意味着 LLM 在用户提问之前就已经知道了项目的基本结构，减少了第一次搜索的开销。代价是系统提示词变长，但对于编码场景来说这是值得的。

### 8.4 项目上下文注入

```go
func getContextFromPaths() string {
    onceContext.Do(func() {
        contextContent = processContextPaths(workDir, contextPaths)
    })
    return contextContent
}
```

`sync.Once` 确保上下文文件只读取一次。默认的 contextPaths 包括：

```text
.github/copilot-instructions.md
.cursorrules
.cursor/rules/
CLAUDE.md
CLAUDE.local.md
opencode.md
opencode.local.md
OpenCode.md
```

这些路径覆盖了主流 AI 编码工具的配置文件格式。OpenCode 采用了"兼容并蓄"的策略 -- 它读取 Claude Code 的 CLAUDE.md、Cursor 的 .cursorrules、Copilot 的 instructions.md，统一注入到自己的上下文中。用户从其他工具迁移到 OpenCode 时不需要重新写配置文件。

文件读取使用并发 goroutine + WaitGroup，每个路径独立处理，最终通过 channel 收集结果。

---

## 9. Provider 抽象与流式重试

### 9.1 baseProvider 泛型结构

```go
type baseProvider[C ProviderClient] struct {
    options providerClientOptions
    client  C
}
```

`baseProvider` 使用 Go 泛型参数化客户端类型。创建 Provider 时根据 `ModelProvider` 选择具体的客户端实现：

```go
switch providerName {
case models.ProviderAnthropic:
    return &baseProvider[AnthropicClient]{...}
case models.ProviderOpenAI:
    return &baseProvider[OpenAIClient]{...}
case models.ProviderGemini:
    return &baseProvider[GeminiClient]{...}
// ... 更多 provider
}
```

这种设计使得添加新的 Provider 只需要实现 `ProviderClient` 接口（`send` + `stream` 两个方法），无需修改 `baseProvider`。

### 9.2 Anthropic 的思考模式

```go
func (a *anthropicClient) preparedMessages(...) anthropic.MessageNewParams {
    var thinkingParam anthropic.ThinkingConfigParamUnion
    if a.options.shouldThink != nil && a.options.shouldThink(messageContent) {
        thinkingParam = anthropic.ThinkingConfigParamOfEnabled(
            int64(float64(a.providerOptions.maxTokens) * 0.8),
        )
    }
}
```

Anthropic 的 extended thinking 功能通过一个动态判断函数 `shouldThink` 控制。默认实现只检查用户消息中是否包含 "think"：

```go
func DefaultShouldThinkFn(s string) bool {
    return strings.Contains(strings.ToLower(s), "think")
}
```

思考 token 预算设为 `maxTokens * 0.8`，意味着 80% 的 token 预算分配给思考，20% 留给输出。这只在 Coder Agent 上启用（`agentName == config.AgentCoder`），Title 和 Summarizer 不需要。

### 9.3 流式重试机制

Anthropic client 的 `stream` 方法内置了重试循环：

```go
func (a *anthropicClient) stream(...) <-chan ProviderEvent {
    eventChan := make(chan ProviderEvent)
    go func() {
        for {
            attempts++
            anthropicStream := a.client.Messages.NewStreaming(ctx, preparedMessages)
            // ... 处理流
            err := anthropicStream.Err()
            retry, after, retryErr := a.shouldRetry(attempts, err)
            if retry {
                select {
                case <-ctx.Done():
                    // 取消
                case <-time.After(time.Duration(after) * time.Millisecond):
                    continue  // 重新建立流
                }
            }
        }
    }()
}
```

重试只在 429（rate limit）和 529（overloaded）状态下触发，最多重试 8 次。退避策略是指数退避 + 20% 抖动。重试时整个流重新建立，之前已经发送到 `eventChan` 的事件不会撤回 -- 这意味着调用者可能收到部分重复的事件。但在 Agent 的 `streamAndHandleEvents` 中，这些事件只是追加内容到 assistantMsg，少量重复不会造成严重问题。

---

## 10. 设计精妙之处

### 10.1 标题生成的完全异步

```go
if len(msgs) == 0 {
    go func() {
        defer logging.RecoverPanic("agent.Run", func() {
            logging.ErrorPersist("panic while generating title")
        })
        titleErr := a.generateTitle(context.Background(), sessionID, content)
        // 错误只记录日志，不影响主流程
    }()
}
```

标题生成使用 `context.Background()` 而非 `genCtx`，意味着即使用户取消了主请求，标题生成仍会继续。因为标题是会话的元数据，不属于对话的一部分。标题失败只记录日志，不返回错误 -- 因为标题对于对话来说是一个"nice-to-have"而非必需品。

### 10.2 Attachment 的按需过滤

```go
if !a.provider.Model().SupportsAttachments && attachments != nil {
    attachments = nil
}
```

不是所有模型都支持图片等附件（例如某些本地模型或 GROQ）。在 Run 入口处检查模型的 `SupportsAttachments` 能力，不支持则静默过滤。这避免了在 Provider 层处理"模型不支持附件"的错误，将兼容性检查前置到了 Agent 层。

### 10.3 Token 使用统计的精细化

```go
cost := model.CostPer1MInCached/1e6*float64(usage.CacheCreationTokens) +
    model.CostPer1MOutCached/1e6*float64(usage.CacheReadTokens) +
    model.CostPer1MIn/1e6*float64(usage.InputTokens) +
    model.CostPer1MOut/1e6*float64(usage.OutputTokens)

sess.PromptTokens = usage.InputTokens + usage.CacheCreationTokens
sess.CompletionTokens = usage.OutputTokens + usage.CacheReadTokens
```

费用计算区分了 4 种 token 类型：普通输入、缓存创建、缓存读取、输出。其中缓存创建和读取的价格低于普通输入/输出。Token 统计中，`PromptTokens` 包含了缓存创建的 token（因为它们本质上也是输入），`CompletionTokens` 包含了缓存读取的 token。

### 10.4 cleanMessages 的防御性过滤

```go
func (p *baseProvider[C]) cleanMessages(messages []message.Message) (cleaned []message.Message) {
    for _, msg := range messages {
        if len(msg.Parts) == 0 {
            continue  // 跳过空消息
        }
        cleaned = append(cleaned, message)
    }
    return
}
```

在发送消息给 LLM 之前，过滤掉空消息。这是对上游数据完整性的防御 -- 如果消息存储中存在没有内容的消息（例如被取消的 assistant 消息），直接发送给 LLM 可能导致 API 错误。

### 10.5 设计局限

**无最大迭代次数**：ReAct 循环没有迭代上限，完全依赖 LLM 自行判断何时停止。如果 LLM 陷入"工具调用死循环"，理论上会一直循环下去，直到 token 耗尽或用户手动取消。

**工具顺序执行**：同一响应中的多个工具调用按顺序执行，不支持并行。LLM 请求 3 个文件读取时，需要依次等待。对于只读工具，并行执行是安全的，可以显著提升效率。

**摘要无自动触发**：`AutoCompact` 配置存在但未实现。长对话中 token 增长不受控，依赖用户手动触发摘要。

**EventToolUseDelta 被忽略**：Provider 层产生了工具参数的流式 delta 事件，但 Agent 层注释掉了对它的处理。这意味着工具参数只有在 `EventToolUseStop` 时才能获得完整内容，无法实现"参数流式显示"的 UI 效果。

---

## 11. 总结

OpenCode 的 Agent 循环系统是一个**事件驱动的 ReAct 循环**，核心设计可以用"简洁务实"四个字概括。

**做得好的地方**：
- Go 惯用法的运用（channel、goroutine、sync.Map、context）与语言特性高度契合
- 泛型 pubsub.Broker 实现了一次编写、全项目复用
- 两层事件模型（Provider 细粒度 vs Agent 粗粒度）合理隔离了关注点
- 每个 delta 事件都持久化，提供了崩溃安全保证
- 多 Agent 角色分工清晰，各自拥有独立的 Provider 和工具集
- 摘要消息的角色转换（Assistant -> User）是一个经过思考的设计

**可以改进的地方**：
- 缺少 ReAct 循环的最大迭代次数保护
- 工具调用串行执行，只读工具可以并行
- 自动摘要功能未实现
- MCP 工具的动态加载缺少热更新能力
- 缺少 Prompt Too Long 等错误的自动恢复机制

这些局限不是设计缺陷，而是项目当前阶段的自然结果 -- 作为一个开源的轻量级 CLI 工具，优先保证核心链路的正确性，复杂功能留待后续迭代。
