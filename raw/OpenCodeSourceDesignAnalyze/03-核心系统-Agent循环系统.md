# OpenCode 源代码深度分析 - Agent 循环系统

> **分析日期**: 2026年4月11日
> **项目**: OpenCode (opencode-ai)
> **核心文件**: `internal/llm/agent/agent.go` (约 550 行)

---

## 1. Agent 核心架构

### 1.1 整体设计

OpenCode 的 Agent 系统采用**经典的 ReAct 循环**（Reasoning + Acting），以 Go 语言实现，整体架构比 Claude Code 更为简洁。核心组件通过组合而非继承构建：

```go
type agent struct {
    *pubsub.Broker[AgentEvent]    // 嵌入事件总线
    sessions       session.Service // 会话管理
    messages       message.Service // 消息持久化
    tools          []tools.BaseTool // 工具集
    provider       provider.Provider // 主 LLM 提供者
    titleProvider  provider.Provider // 标题生成（独立模型）
    summarizeProvider provider.Provider // 摘要生成（独立模型）
    activeRequests sync.Map          // 忙闲状态追踪
}
```

**关键设计洞察**：
- `pubsub.Broker[AgentEvent]` 通过**嵌入（embedding）**直接获得 Publish/Subscribe 能力，而非通过接口间接调用。这是 Go 中"组合优于继承"的典型实践。
- Agent 结构体是**私有的**（小写 `agent`），外部只能通过 `Service` 接口交互，实现了接口隔离。
- 三个独立的 `provider.Provider`（主模型、标题、摘要）体现了**关注点分离**：标题和摘要使用轻量级模型，不占用主对话的 context window。

### 1.2 多 Agent 角色

OpenCode 定义了 4 种 Agent 角色，各司其职：

| Agent 角色 | 常量 | 职责 | 独立 Provider |
|-----------|------|------|--------------|
| Coder | `AgentCoder` | 主编码 Agent，处理用户编码任务 | 是（主 provider） |
| Title | `AgentTitle` | 为会话生成标题（<50 字符） | 是（仅 Coder 创建） |
| Task | `AgentTask` | 子任务 Agent，处理工具调用的子问题 | 是 |
| Summarizer | `AgentSummarizer` | 会话摘要/压缩 | 是（仅 Coder 创建） |

```go
// 只有 Coder Agent 才会创建 title 和 summarize provider
if agentName == config.AgentCoder {
    titleProvider, err = createAgentProvider(config.AgentTitle)
    summarizeProvider, err = createAgentProvider(config.AgentSummarizer)
}
```

**设计评价**：与 Claude Code 的 Agent 系统（支持 built-in/custom/plugin 动态加载、Fork 分叉、协调器模式）相比，OpenCode 的多 Agent 角色是**静态配置**的。这种设计更简单、更可预测，但缺乏 Claude Code 的灵活性和可扩展性。

---

## 2. Agent 核心循环：Run 方法

### 2.1 状态机流程图

```mermaid
flowchart TD
    A[用户输入: Run content] --> B{会话是否繁忙?}
    B -->|是| Z[返回 ErrSessionBusy]
    B -->|否| C[创建 context.WithCancel]
    C --> D[存储 cancel 到 activeRequests]
    D --> E[启动 goroutine]

    subgraph processGeneration
        E --> F[列出历史消息]
        F --> G{消息为空?}
        G -->|是| H[异步启动标题生成<br/>go generateTitle]
        G -->|否| I[获取 Session]
        H --> I
        I --> J{存在 SummaryMessageID?}
        J -->|是| K[裁剪历史<br/>msgs = msgs[summaryMsgInex:]]
        J -->|否| L[构建 msgHistory]
        K --> L
        L --> M[创建并追加 UserMessage]

        M --> N{检查 ctx.Done}
        N -->|已取消| O[返回 ErrRequestCancelled]
        N -->|未取消| P[streamAndHandleEvents<br/>调用 Provider StreamResponse]

        P --> Q[创建空的 AssistantMessage]
        Q --> R[流式处理 Provider 事件]

        R --> S{事件类型?}
        S -->|ContentDelta| T[AppendContent + Update]
        S -->|ThinkingDelta| U[AppendReasoningContent + Update]
        S -->|ToolUseStart| V[AddToolCall + Update]
        S -->|ToolUseStop| W[FinishToolCall + Update]
        S -->|Complete| X[SetToolCalls + AddFinish + TrackUsage]
        S -->|Error| Y[返回错误]

        T --> R
        U --> R
        V --> R
        W --> R
        X --> Z1{FinishReason == ToolUse?}
        Z1 -->|是| AA[执行工具]
        Z1 -->|否| AB[返回 Response Event]

        AA --> AC[遍历 ToolCalls<br/>逐个执行 tool.Run]
        AC --> AD{权限拒绝?}
        AD -->|是| AE[标记 PermissionDenied<br/>取消后续工具]
        AD -->|否| AF[记录 ToolResult]

        AE --> AG[创建 Tool Role Message<br/>包含所有 ToolResult]
        AF --> AG
        AG --> L2[msgHistory += AssistantMessage + ToolResults]
        L2 --> N

        AB --> AH[循环结束]
    end

    AH --> AI[Delete from activeRequests]
    AI --> AJ[Publish + 关闭 events chan]

    style Z fill:#ffebee
    style AH fill:#e8f5e9
    style AB fill:#e8f5e9
```

### 2.2 核心循环代码

```go
// processGeneration 中的核心 for 循环
for {
    // 取消检查（每轮迭代前）
    select {
    case <-ctx.Done():
        return a.err(ctx.Err())
    default:
    }

    agentMessage, toolResults, err := a.streamAndHandleEvents(ctx, sessionID, msgHistory)
    if err != nil {
        if errors.Is(err, context.Canceled) {
            agentMessage.AddFinish(message.FinishReasonCanceled)
            a.messages.Update(context.Background(), agentMessage)
            return a.err(ErrRequestCancelled)
        }
        return a.err(fmt.Errorf("failed to process events: %w", err))
    }

    // 关键分支：工具调用 vs 完成
    if agentMessage.FinishReason() == message.FinishReasonToolUse && toolResults != nil {
        // 需要继续循环：将 assistant 回复和工具结果追加到历史
        msgHistory = append(msgHistory, agentMessage, *toolResults)
        continue
    }

    // 完成：返回最终响应
    return AgentEvent{
        Type:    AgentEventTypeResponse,
        Message: agentMessage,
        Done:    true,
    }
}
```

**设计评价**：这是一个**经典的 ReAct 循环**，与 Claude Code 的 `queryLoop` 在概念上等价，但实现上更加简洁：

| 对比维度 | OpenCode | Claude Code |
|---------|----------|-------------|
| 循环载体 | `for` 循环 + goroutine | `async function*` 生成器 |
| 状态管理 | `msgHistory` 原地 append | 不可变 State 整体替换 |
| 上下文管理 | 手动裁剪 SummaryMessage | 四层压缩 (History Snip / Microcompact / Context Collapse / Auto Compact) |
| 流式产出 | `chan AgentEvent` | `AsyncGenerator<SDKMessage>` |
| 错误恢复 | 无自动恢复 | Prompt Too Long / Max Tokens 恢复 + Fallback 模型 |

OpenCode 选择 Go channel 而非 async generator，是因为 Go 原生支持 channel 作为一等公民的并发原语，这种选择与语言特性高度一致。

---

## 3. 事件系统：pubsub.Broker

### 3.1 通用泛型 Broker

OpenCode 实现了一个**泛型发布-订阅总线**，Agent 通过嵌入 `*pubsub.Broker[AgentEvent]` 获得事件能力：

```go
type Broker[T any] struct {
    subs      map[chan Event[T]]struct{}
    mu        sync.RWMutex
    done      chan struct{}
    subCount  int
    maxEvents int
}
```

**关键设计**：
- **泛型**：`Broker[T any]` 可用于任何事件类型（AgentEvent、Session 等），实现代码复用
- **非阻塞 Publish**：使用 `select { case sub <- event: default: }` 防止慢订阅者阻塞发布者
- **优雅关闭**：`Shutdown()` 关闭 `done` channel，所有订阅者自动收到信号并清理
- **上下文感知订阅**：`Subscribe(ctx)` 在 context 取消时自动取消订阅

```go
func (b *Broker[T]) Publish(t EventType, payload T) {
    // 快照订阅者列表（避免持有锁期间阻塞）
    subscribers := make([]chan Event[T], 0, len(b.subs))
    for sub := range b.subs {
        subscribers = append(subscribers, sub)
    }
    b.mu.RUnlock()

    event := Event[T]{Type: t, Payload: payload}

    for _, sub := range subscribers {
        select {
        case sub <- event:  // 快速订阅者正常接收
        default:            // 慢订阅者直接丢弃
        }
    }
}
```

**设计评价**：这个"慢订阅者丢弃"策略（`default` 分支）是一个务实的选择。在 CLI 工具场景中，UI 渲染消费速度远慢于 LLM token 产出速度，丢弃部分中间事件不会丢失关键信息（最终状态由 `Done: true` 的事件保证）。这与 Claude Code 的流式 SSE 输出有异曲同工之处。

### 3.2 AgentEvent 类型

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
    SessionID string   // 仅 Summarize 事件使用
    Progress  string   // 仅 Summarize 事件使用
    Done      bool
}
```

只有 3 种事件类型，极其精简。对比 Claude Code 的 `MessageUpdate` 类型（包含 assistant/user/progress/tool_use/result 等十几种变体），OpenCode 的事件模型是一个**极简设计**。

---

## 4. 会话忙闲管理：activeRequests

### 4.1 sync.Map 并发安全设计

```go
type agent struct {
    activeRequests sync.Map  // key: sessionID, value: context.CancelFunc
}
```

`sync.Map` 是 Go 标准库中的并发安全 map，专为**读多写少**场景优化。

### 4.2 忙闲检查

```go
func (a *agent) IsSessionBusy(sessionID string) bool {
    _, busy := a.activeRequests.Load(sessionID)
    return busy
}

func (a *agent) IsBusy() bool {
    busy := false
    a.activeRequests.Range(func(key, value interface{}) bool {
        if cancelFunc, ok := value.(context.CancelFunc); ok {
            if cancelFunc != nil {
                busy = true
                return false // 停止迭代
            }
        }
        return true
    })
    return busy
}
```

### 4.3 取消机制

```go
func (a *agent) Cancel(sessionID string) {
    // 取消常规请求
    if cancelFunc, exists := a.activeRequests.LoadAndDelete(sessionID); exists {
        if cancel, ok := cancelFunc.(context.CancelFunc); ok {
            cancel()
        }
    }
    // 取消摘要请求（使用 "-summarize" 后缀区分）
    if cancelFunc, exists := a.activeRequests.LoadAndDelete(sessionID + "-summarize"); exists {
        if cancel, ok := cancelFunc.(context.CancelFunc); ok {
            cancel()
        }
    }
}
```

**设计评价**：使用 `LoadAndDelete` 原子操作确保取消和清理是一次性完成的，避免了 TOCTOU（time-of-check-time-of-use）竞态条件。摘要请求使用 `sessionID + "-summarize"` 作为 key 是一种**命名空间隔离**技巧，简单有效。

---

## 5. 上下文管理：消息历史与系统提示词

### 5.1 系统提示词构建

```mermaid
flowchart TD
    A[createAgentProvider] --> B[获取 Agent 配置]
    B --> C[根据 AgentName 选择 prompt]

    C --> D{AgentName}
    D -->|AgentCoder| E[CoderPrompt<br/>baseAnthropicCoderPrompt / baseOpenAICoderPrompt]
    D -->|AgentTitle| F[TitlePrompt<br/>50字符标题]
    D -->|AgentTask| G[TaskPrompt<br/>子任务Agent]
    D -->|AgentSummarizer| H[SummarizerPrompt<br/>对话摘要]

    E --> I[添加 Environment Info<br/>cwd, git, platform, date, ls]
    G --> I
    I --> J{存在 ContextPaths?}
    J -->|是| K[并发读取 .md / AGENTS.md 等]
    J -->|否| L[构建 Provider]
    K --> L

    L --> M[WithSystemMessage prompt]
    M --> N[创建 Provider]

    style E fill:#e3f2fd
    style F fill:#e8f5e9
    style G fill:#fff3e0
    style H fill:#f3e5f5
```

### 5.2 提示词的 Provider 差异

OpenCode 为 Anthropic 和 OpenAI 提供了**不同的基础提示词**：

- **Anthropic** (`baseAnthropicCoderPrompt`): 强调 "OpenCode" 品牌身份，包含详细的编码指南、语气风格（极简回答、少于 4 行）、项目记忆文件（OpenCode.md）
- **OpenAI** (`baseOpenAICoderPrompt`): 强调 "terminal-based agentic coding assistant built by OpenAI"，包含更长的编码规范和完成检查清单

```go
basePrompt := baseAnthropicCoderPrompt
switch provider {
case models.ProviderOpenAI:
    basePrompt = baseOpenAICoderPrompt
}
```

**设计评价**：这种 provider 差异化的提示词设计是合理的，因为不同模型的指令遵循能力和输出风格不同。Anthropic 模型通常对结构化指令响应更好（所以提示词更结构化），而 OpenAI 模型需要更多的具体示例和约束。

### 5.3 项目上下文注入

```go
func getContextFromPaths() string {
    onceContext.Do(func() {
        contextContent = processContextPaths(workDir, contextPaths)
    })
    return contextContent
}
```

通过 `sync.Once` 确保上下文文件只读取一次，避免重复 I/O。读取路径由 `config.ContextPaths` 配置，通常包含 `AGENTS.md`、`CLAUDE.md`、`OpenCode.md` 等文件。

**并发读取**：每个 context path 在独立的 goroutine 中处理，通过 `sync.WaitGroup` + channel 收集结果。

### 5.4 摘要裁剪（Summarize Window）

```go
if session.SummaryMessageID != "" {
    summaryMsgInex := -1
    for i, msg := range msgs {
        if msg.ID == session.SummaryMessageID {
            summaryMsgInex = i
            break
        }
    }
    if summaryMsgInex != -1 {
        msgs = msgs[summaryMsgInex:]
        msgs[0].Role = message.User  // 关键：将摘要消息的角色改为 User
    }
}
```

**设计洞察**：当会话经过摘要后，OpenCode 不会将完整的摘要作为独立消息发送给模型。而是将摘要消息的 Role 改为 `User`，并裁剪掉之前的所有历史。这相当于让模型"从摘要处重新开始"，而非"从完整历史 + 摘要处继续"。

**与 Claude Code 对比**：Claude Code 采用四层压缩策略，其中 Context Collapse 将摘要存储在独立 store 中，在构建 API 请求时动态注入。OpenCode 的方式更粗暴但更可靠 -- 直接截断消息数组并修改角色，减少了消息结构的复杂性。

---

## 6. 工具调度流程

### 6.1 流式事件处理

```go
func (a *agent) streamAndHandleEvents(ctx context.Context, sessionID string, msgHistory []message.Message) (message.Message, *message.Message, error) {
    ctx = context.WithValue(ctx, tools.SessionIDContextKey, sessionID)
    eventChan := a.provider.StreamResponse(ctx, msgHistory, a.tools)

    // 预先创建空的 AssistantMessage（用于流式填充）
    assistantMsg, err := a.messages.Create(ctx, sessionID, message.CreateMessageParams{
        Role:  message.Assistant,
        Parts: []message.ContentPart{},
        Model: a.provider.Model().ID,
    })

    // 流式处理
    for event := range eventChan {
        a.processEvent(ctx, sessionID, &assistantMsg, event)
    }

    // 执行工具调用
    toolCalls := assistantMsg.ToolCalls()
    for i, toolCall := range toolCalls {
        // ... 查找工具、执行、记录结果
    }

    // 创建 Tool Role Message
    if len(toolResults) > 0 {
        msg, err := a.messages.Create(context.Background(), sessionID, message.CreateMessageParams{
            Role:  message.Tool,
            Parts: parts,
        })
        return assistantMsg, &msg, nil
    }
}
```

### 6.2 事件到消息的映射

```mermaid
sequenceDiagram
    participant LLM as LLM Provider
    participant Agent as Agent
    participant Msg as Message Store
    participant Tools as Tool Registry

    LLM->>Agent: EventContentDelta("I'll read the file")
    Agent->>Msg: AppendContent + Update
    LLM->>Agent: EventThinkingDelta("Let me analyze...")
    Agent->>Msg: AppendReasoningContent + Update
    LLM->>Agent: EventToolUseStart{name: "ReadFile", input: "..."}
    Agent->>Msg: AddToolCall + Update
    LLM->>Agent: EventToolUseStop
    Agent->>Msg: FinishToolCall + Update
    LLM->>Agent: EventComplete
    Agent->>Msg: SetToolCalls + AddFinish + TrackUsage

    Agent->>Agent: 遍历 ToolCalls
    Agent->>Tools: tool.Run(ctx, ToolCall)
    Tools-->>Agent: ToolResponse{Content, IsError}
    Agent->>Msg: 创建 Tool Role Message
```

### 6.3 权限拒绝的级联取消

```go
if errors.Is(toolErr, permission.ErrorPermissionDenied) {
    toolResults[i] = message.ToolResult{
        ToolCallID: toolCall.ID,
        Content:    "Permission denied",
        IsError:    true,
    }
    // 级联取消后续所有工具调用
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

**设计洞察**：当用户拒绝一个工具调用时，后续所有并行的工具调用也被标记为取消。这与 Claude Code 的 Bash 错误级联取消兄弟进程的设计理念一致。

### 6.4 工具未找到的容错

```go
if tool == nil {
    toolResults[i] = message.ToolResult{
        ToolCallID: toolCall.ID,
        Content:    fmt.Sprintf("Tool not found: %s", toolCall.Name),
        IsError:    true,
    }
    continue
}
```

当 LLM 返回了不存在的工具名称时，不会崩溃，而是返回一个错误结果。这种**优雅降级**确保了 LLM 幻觉不会导致系统崩溃。

---

## 7. 取消/中断机制

### 7.1 三层取消检查

```mermaid
flowchart TD
    subgraph Layer1[第一层: Run 入口]
        A1[IsSessionBusy 检查] --> A2[context.WithCancel]
        A2 --> A3[activeRequests.Store cancel]
    end

    subgraph Layer2[第二层: processGeneration 循环]
        B1[for 循环开始] --> B2{ctx.Done?}
        B2 -->|是| B3[返回 ErrRequestCancelled]
        B2 -->|否| B4[streamAndHandleEvents]
    end

    subgraph Layer3[第三层: streamAndHandleEvents]
        C1[for event := range eventChan] --> C2{processEvent ctx.Done?}
        C2 -->|是| C3[finishMessage Canceled]
        C2 -->|否| C4[处理事件]

        C5[工具执行循环] --> C6{ctx.Done?}
        C6 -->|是| C7[标记剩余工具为 canceled]
        C6 -->|否| C8[tool.Run]
    end

    A3 --> B1
    B4 --> C1

    style B3 fill:#ffebee
    style C3 fill:#ffebee
    style C7 fill:#ffebee
```

**三层防御**：
1. **入口层**：`ctx.Done()` 在 `processGeneration` 循环开头检查
2. **流式层**：`processEvent` 开头检查 `ctx.Done()`，event_chan 遍历中也检查
3. **工具层**：工具执行循环中检查，并级联取消未执行的工具

### 7.2 Cancel 方法的 LoadAndDelete 原子性

```go
func (a *agent) Cancel(sessionID string) {
    if cancelFunc, exists := a.activeRequests.LoadAndDelete(sessionID); exists {
        if cancel, ok := cancelFunc.(context.CancelFunc); ok {
            cancel()
        }
    }
}
```

`LoadAndDelete` 是原子操作，确保：
- 取消和删除在一次操作中完成
- 不会存在"已取消但未删除"的悬挂状态
- 不会存在"已删除但未取消"的资源泄漏

---

## 8. 自动压缩（Summarize）触发逻辑

### 8.1 Summarize 流程

```mermaid
flowchart TD
    A[用户/系统触发 Summarize] --> B{summarizeProvider 可用?}
    B -->|否| Z[返回错误]
    B -->|是| C{会话繁忙?}
    C -->|是| Z
    C -->|否| D[创建 summarizeCtx + cancel]
    D --> E[activeRequests.Store sessionID-summarize]
    E --> F[启动 goroutine]

    F --> G[Publish: Starting]
    G --> H[List 所有消息]
    H --> I{消息为空?}
    I -->|是| J[返回错误]
    I -->|否| K[Publish: Analyzing]

    K --> L[添加系统提示词<br/>"Provide a detailed but concise summary..."]
    L --> M[Publish: Generating]
    M --> N[summarizeProvider.SendMessages<br/>无工具调用]
    N --> O{摘要为空?}
    O -->|是| P[返回错误]
    O -->|否| Q[Publish: Creating]

    Q --> R[创建 SummaryMessage<br/>Role: Assistant + Finish]
    R --> S[保存 SummaryMessageID 到 Session]
    S --> T[更新 token 使用统计]
    T --> U[Publish: Summary Complete<br/>SessionID]

    style Z fill:#ffebee
    style U fill:#e8f5e9
```

### 8.2 Summarize 的关键设计

```go
summarizePrompt := "Provide a detailed but concise summary of our conversation above. Focus on information that would be helpful for continuing the conversation, including what we did, what we're doing, which files we're working on, and what we're going to do next."
```

**与 Claude Code 的对比**：

| 维度 | OpenCode Summarize | Claude Code Auto Compact |
|------|-------------------|------------------------|
| 触发方式 | 手动调用 `Summarize()` | 自动触发（token 阈值） |
| 触发时机 | 用户决定 | `contextWindow - 13K buffer` |
| 压缩策略 | 全量摘要 + 截断历史 | 四层渐进式压缩 |
| 失败重试 | 无 | 连续失败熔断（3次） |
| 模型选择 | 独立 summarizeProvider | 可使用主模型或 forked agent |
| 摘要存储 | `session.SummaryMessageID` | 独立 store + 动态注入 |

**设计评价**：OpenCode 的 Summarize 是**手动触发**的，缺乏 Claude Code 的自动阈值检测（`getAutoCompactThreshold()`）。这意味着用户需要自己判断何时压缩上下文。好处是实现简单、行为可预测；坏处是长对话中可能错过最佳压缩时机。

---

## 9. Title 生成机制

### 9.1 异步标题生成

```go
// processGeneration 中
if len(msgs) == 0 {
    go func() {
        defer logging.RecoverPanic("agent.Run", func() {
            logging.ErrorPersist("panic while generating title")
        })
        titleErr := a.generateTitle(context.Background(), sessionID, content)
        if titleErr != nil {
            logging.ErrorPersist(fmt.Sprintf("failed to generate title: %v", titleErr))
        }
    }()
}
```

**关键设计**：
- **触发条件**：仅在新会话的第一条消息时（`len(msgs) == 0`）触发
- **异步非阻塞**：在独立 goroutine 中运行，使用 `context.Background()` 不受用户取消影响
- **panic 恢复**：使用 `logging.RecoverPanic` 包裹，标题生成失败不影响主对话
- **独立 session**：标题生成会创建一个独立的子 session（`title-{parentSessionID}`）

### 9.2 标题提示词

```go
func TitlePrompt(_ models.ModelProvider) string {
    return `you will generate a short title based on the first message a user begins a conversation with
- ensure it is not more than 50 characters long
- the title should be a summary of the user's message
- it should be one line long
- do not use quotes or colons
- the entire text you return will be used as the title`
}
```

**设计评价**：50 字符限制 + 单行 + 无引号/冒号，这些约束非常适合 CLI 界面的窄显示空间。与 Claude Code 的标题生成（通常在 UI 中有更多空间）相比，这个约束更加严格。

---

## 10. 费用追踪

```go
func (a *agent) TrackUsage(ctx context.Context, sessionID string, model models.Model, usage provider.TokenUsage) error {
    cost := model.CostPer1MInCached/1e6*float64(usage.CacheCreationTokens) +
        model.CostPer1MOutCached/1e6*float64(usage.CacheReadTokens) +
        model.CostPer1MIn/1e6*float64(usage.InputTokens) +
        model.CostPer1MOut/1e6*float64(usage.OutputTokens)

    sess.Cost += cost
    sess.CompletionTokens = usage.OutputTokens + usage.CacheReadTokens
    sess.PromptTokens = usage.InputTokens + usage.CacheCreationTokens
}
```

**设计洞察**：费用计算区分了**缓存创建**和**缓存读取**的不同价格。这是 Anthropic prompt caching 等特性的直接体现。

---

## 11. 精妙设计分析

### 11.1 事件通道的生命周期管理

```go
func (a *agent) Run(...) (<-chan AgentEvent, error) {
    events := make(chan AgentEvent)
    // ...
    go func() {
        defer func() {
            a.Publish(pubsub.CreatedEvent, result)
            events <- result
            close(events)  // 关键：确保通道关闭
        }()
        // ... 处理逻辑
    }()
    return events, nil
}
```

`defer` 块中先 Publish（通知所有订阅者），再发送最终事件到 `events` channel，最后 `close(events)`。这确保了：
1. pubsub 订阅者收到最终事件
2. 直接消费者（通过返回的 channel）收到最终事件
3. channel 关闭，`range events` 循环正常退出

### 11.2 Provider 事件的实时消息更新

```go
func (a *agent) processEvent(ctx context.Context, sessionID string, assistantMsg *message.Message, event provider.ProviderEvent) error {
    switch event.Type {
    case provider.EventContentDelta:
        assistantMsg.AppendContent(event.Content)
        return a.messages.Update(ctx, *assistantMsg)  // 每收到一个 delta 就持久化
    case provider.EventThinkingDelta:
        assistantMsg.AppendReasoningContent(event.Content)
        return a.messages.Update(ctx, *assistantMsg)
    // ...
    }
}
```

**设计洞察**：每个 token 级别的 delta 都会触发一次数据库写入。这看起来效率低下，但在 CLI 场景中，这确保了：
- 即使进程崩溃，已生成的内容也不会丢失
- UI 可以实时从数据库读取最新状态
- 简化了崩溃恢复逻辑

### 11.3 Monkey Patch 注释

```go
// Monkey patch for Copilot Sonnet-4 tool repetition obfuscation
// if strings.HasPrefix(toolCall.Name, availableTool.Info().Name) &&
//     strings.HasPrefix(toolCall.Name, availableTool.Info().Name+availableTool.Info().Name) {
//     tool = availableTool
//     break
// }
```

注释掉的代码暗示了 Copilot Sonnet-4 模型存在**工具名混淆**问题（可能重复工具名称），但当前版本选择了不启用此修补。这反映了 OpenCode 在面对不同 LLM provider 的 quirks 时的实用主义态度。

---

## 12. 与 Claude Code Agent 循环的对比

### 12.1 架构对比

| 维度 | OpenCode | Claude Code |
|------|----------|-------------|
| **语言** | Go | TypeScript |
| **循环载体** | `for` + goroutine + channel | `async function*` 生成器 |
| **状态管理** | `msgHistory` 原地 append | 不可变 State 整体替换 |
| **事件模型** | 泛型 pubsub.Broker + chan | AsyncGenerator + SDK Message |
| **上下文压缩** | 手动 Summarize + 截断 | 四层渐进式自动压缩 |
| **错误恢复** | 无自动恢复 | Prompt Too Long / Max Tokens / Fallback Model |
| **子 Agent** | Task Agent（静态角色） | Fork/Remote/In-Process/Dream（动态类型） |
| **工具并发** | 顺序执行 | 并发安全工具并行 + 非并发安全串行 |
| **权限系统** | 基础 permission 检查 | 5 层权限防线（validate/permission/hook/policy/classifier） |
| **Token 预算** | 无（依赖模型默认 maxTokens） | 自主 token 预算 + 自动调整 |
| **费用追踪** | 内置（区分缓存/非缓存） | 通过 Session 统计 |

### 12.2 设计哲学差异

**OpenCode：极简主义**
- 代码行数约 550 行（核心 agent.go）
- 3 种事件类型
- 手动触发压缩
- 顺序工具执行
- 无自动错误恢复

**Claude Code：功能完备主义**
- 代码行数数千行（分散在多个模块）
- 十几种消息/事件类型
- 自动四层压缩
- 并发工具执行
- 完整的错误恢复链路

### 12.3 适用场景

- **OpenCode** 适合：CLI 工具、轻量级编码助手、资源受限环境、可预测行为
- **Claude Code** 适合：复杂项目、长时间对话、需要高并发工具、需要自主上下文管理

---

## 13. 总结

OpenCode 的 Agent 循环系统是一个**精简但功能完整**的 ReAct 循环实现。它的核心优势在于：

1. **简洁性**：核心循环不到 600 行，逻辑清晰，易于理解和维护
2. **Go 惯用法**：channel、goroutine、sync.Map、context 的合理使用
3. **泛型复用**：pubsub.Broker 的泛型设计实现了一次编写、多处使用
4. **Provider 抽象**：统一了 Anthropic、OpenAI、Gemini、Bedrock 等多 provider 的差异

同时，与 Claude Code 相比，它在以下方面存在明显差距：

1. **缺乏自动上下文压缩**：需要用户手动触发 Summarize
2. **缺乏错误恢复**：Prompt Too Long 等场景下无法自动恢复
3. **缺乏工具并发**：工具调用严格按顺序执行
4. **缺乏动态 Agent 扩展**：Agent 角色是预定义的，不支持运行时加载

这些差距不是设计缺陷，而是**产品定位不同**的必然结果：OpenCode 定位为一个轻量的 CLI 工具，而 Claude Code 定位为一个全功能的编码代理。
