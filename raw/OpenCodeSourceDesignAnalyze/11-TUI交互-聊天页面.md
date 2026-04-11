# 11 - TUI 交互：聊天页面

> 基于 OpenCode 源码深度分析
> 源文件: `internal/tui/page/chat.go`, `internal/tui/components/chat/*.go`

---

## 一、页面架构总览

Chat 页面是整个 TUI 的核心交互区域，采用 **SplitPane 分栏 + 底部编辑器** 的三段式布局：

```mermaid
graph TB
    subgraph "App Model (tui.go)"
        AM["appModel"]
        AM --> |overlay| PD["PermissionDialog"]
        AM --> |overlay| SD["SessionDialog"]
        AM --> |overlay| MD["ModelDialog"]
        AM --> |overlay| QD["QuitDialog"]
        AM --> |overlay| HD["HelpDialog"]
    end

    subgraph "Chat Page (page/chat.go)"
        CP["chatPage"]
        CP --> SPL["SplitPaneLayout"]
        SPL --> |left 70%| MC["Messages Container"]
        SPL --> |right 30%| SC["Sidebar Container (dynamic)"]
        SPL --> |bottom 10%| EC["Editor Container"]
        CP -.overlay.-> CD["CompletionDialog"]
    end

    MC --> ML["messagesCmp (viewport)"]
    EC --> ED["editorCmp (textarea)"]
    SC --> SB["sidebarCmp"]

    AM --> CP
```

布局比例由 `splitPaneLayout` 的两个比率控制：
- `ratio = 0.7`：左侧消息区占 70%，右侧 Sidebar 占 30%
- `verticalRatio = 0.9`：上方内容区占 90%，底部编辑器占 10%

**精妙之处**：Sidebar 是**动态挂载**的。初始状态下右侧面板为空（`ClearRightPanel`），仅当用户选择 Session 后才通过 `SetRightPanel()` 挂载 `sidebarCmp`。这避免了无数据时的空白渲染。

```go
// page/chat.go — 动态挂载 Sidebar
func (p *chatPage) setSidebar() tea.Cmd {
    sidebarContainer := layout.NewContainer(
        chat.NewSidebarCmp(p.session, p.app.History),
        layout.WithPadding(1, 1, 1, 1),
    )
    return tea.Batch(p.layout.SetRightPanel(sidebarContainer), sidebarContainer.Init())
}
```

---

## 二、消息渲染组件体系

消息渲染链路分为三层：`message.Message` -> `uiMessage` -> 渲染字符串。

### 2.1 消息类型体系

```mermaid
classDiagram
    class uiMessage {
        +string ID
        +uiMessageType messageType
        +int position
        +int height
        +string content
    }
    class uiMessageType {
        <<enumeration>>
        userType
        assistantType
        toolType
    }
    class message.Message {
        +string ID
        +Role role
        +string content
        +ToolCalls[] toolCalls
        +ToolResults[] toolResults
    }

    message.Message --> uiMessage : render into
    uiMessageType <.. uiMessage
```

### 2.2 用户消息渲染

用户消息通过 `renderUserMessage` 处理，核心特征：

- **左侧粗边框**标识消息边界，使用 `Secondary` 色（与 AI 消息的 `Primary` 色区分）
- **Markdown 渲染**：通过 `styles.GetMarkdownRenderer(width)` 按宽度自适应
- **附件行**：在消息下方水平排列附件标签，文件名超过 10 字符截断为 `xxx...`

```go
// message.go — 用户消息渲染
func renderUserMessage(msg message.Message, isFocused bool, width int, position int) uiMessage {
    style := styles.BaseStyle().
        BorderLeft(true).
        BorderForeground(t.Secondary()).    // 用户消息 = 辅色
        BorderStyle(lipgloss.ThickBorder())
    // ...
    parts := []string{
        styles.ForceReplaceBackgroundWithLipgloss(
            toMarkdown(msg.Content().String(), isFocused, width), t.Background()),
    }
    // 附件行
    if len(styledAttachments) > 0 {
        parts = append(parts, attachmentContent)
    }
}
```

### 2.3 AI 消息渲染

AI 消息渲染是最复杂的，因为需要处理**思考内容 + 正文 + 工具调用链**：

```mermaid
graph TD
    AM["Assistant Message"] --> TC1{"Has Thinking?"}
    TC1 --> |Yes| TH["渲染 Thinking Content"]
    TC1 --> |No| TB["渲染正文内容"]
    TH --> TB
    TB --> TCC["遍历 ToolCalls"]
    TCC --> TCI["渲染每个 ToolCall"]
    TCI --> TF{"ToolCall.Finished?"}
    TF --> |No| WP["显示 Working 状态"]
    TF --> |Yes| TR["查找 ToolResult"]
    TR --> RTR{"有 Result?"}
    RTR --> |Yes| RT["渲染工具输出"]
    RTR --> |No| WT["Waiting for response..."]
    TCI --> NTC{"Name == AgentTool?"}
    NTC --> |Yes| SUB["递归渲染子任务消息"]
```

关键渲染逻辑：

```go
// message.go — AI 消息渲染流程
func renderAssistantMessage(...) []uiMessage {
    // 1. 渲染思考内容
    if thinking && thinkingContent != "" {
        content = renderMessage(thinkingContent, false, ...)
    }

    // 2. 渲染正文（完成或有输出时）
    if content != "" || (finished && finishData.Reason == EndTurn) {
        content = renderMessage(content, false, true, width, info...)
        messages = append(messages, uiMessage{...})
    }

    // 3. 渲染每个工具调用
    for i, toolCall := range msg.ToolCalls() {
        toolCallContent := renderToolMessage(toolCall, ...)
        messages = append(messages, toolCallContent)
    }
    return messages
}
```

**一个 `message.Message` 可能产生多个 `uiMessage`**：正文 1 个 + N 个工具调用各 1 个。这是因为工具调用需要独立展示参数和结果。

### 2.4 工具调用消息渲染

工具消息的设计最为精巧，支持**嵌套渲染**（Task 工具的子任务）和**三种状态**：

| 状态 | 渲染内容 |
|------|----------|
| `!Finished` | 工具名 + 动态状态文本（"Building command..."） |
| `Finished, 有 Result` | 工具名 + 参数摘要 + 渲染后的结果 |
| `Finished, 无 Result` | "Waiting for response..." |

**工具参数摘要**：`renderToolParams` 将 JSON 参数反序列化后提取关键字段，如 Bash 命令首行、文件路径等，避免在终端显示大段 JSON。

**结果高度截断**：`maxResultHeight = 10` 行，防止大型输出撑破布局。

```go
// message.go — 工具结果高度截断
func truncateHeight(content string, height int) string {
    lines := strings.Split(content, "\n")
    if len(lines) > height {
        return strings.Join(lines[:height], "\n")
    }
    return content
}
```

**工具名本地化**：

```go
func toolName(name string) string {
    switch name {
    case agent.AgentToolName:  return "Task"
    case tools.BashToolName:   return "Bash"
    case tools.EditToolName:   return "Edit"
    case tools.FetchToolName:  return "Fetch"
    // ...
    }
    return name
}
```

---

## 三、消息流式更新机制

这是整个聊天页面**最核心的架构设计**。更新链路如下：

```mermaid
sequenceDiagram
    participant LLM as LLM Agent
    participant PS as PubSub
    participant MC as messagesCmp
    participant VP as Viewport
    participant UI as Terminal

    LLM->>PS: pubsub.Event[message.Message]
    PS->>MC: UpdatedEvent / CreatedEvent
    MC->>MC: 更新 messages 列表
    MC->>MC: delete(cachedContent, msg.ID)
    MC->>MC: renderView()
    MC->>VP: viewport.SetContent(...)
    MC->>VP: viewport.GotoBottom()
    VP->>UI: 刷新视图
```

### 3.1 PubSub 驱动

消息更新完全依赖 **PubSub 事件系统**，而非轮询：

```go
// list.go — PubSub 消息处理
case pubsub.Event[message.Message]:
    needsRerender := false
    if msg.Type == pubsub.CreatedEvent {
        // 新消息创建：追加到列表末尾
        m.messages = append(m.messages, msg.Payload)
        delete(m.cachedContent, m.currentMsgID)
        m.currentMsgID = msg.Payload.ID
        needsRerender = true
    } else if msg.Type == pubsub.UpdatedEvent {
        // 消息更新：替换已有消息（流式内容更新）
        for i, v := range m.messages {
            if v.ID == msg.Payload.ID {
                m.messages[i] = msg.Payload
                delete(m.cachedContent, msg.Payload.ID)
                needsRerender = true
                break
            }
        }
    }
    if needsRerender {
        m.renderView()
        // 仅对新消息或最后一条消息的更新自动滚底
        if msg.Type == pubsub.CreatedEvent ||
            msg.Payload.ID == m.messages[len(m.messages)-1].ID {
            m.viewport.GotoBottom()
        }
    }
```

**精妙之处**：
- `CreatedEvent`：Agent 流式输出时，每次有新 chunk 会创建新消息
- `UpdatedEvent`：消息内容更新（如工具结果返回）
- **滚动策略**：仅新消息或最后一条消息更新时自动滚底，用户手动翻阅时不强制回底

### 3.2 渲染缓存机制

`cachedContent` 是按消息 ID 的渲染结果缓存：

```go
type cacheItem struct {
    width   int
    content []uiMessage
}

// 渲染前先检查缓存
if cache, ok := m.cachedContent[msg.ID]; ok && cache.width == m.width {
    m.uiMessages = append(m.uiMessages, cache.content...)
    continue  // 命中缓存，跳过渲染
}
```

**缓存失效时机**：
1. 消息被 PubSub 更新时 → `delete(cachedContent, msg.ID)`
2. 主题切换时 → `delete(cachedContent, msg.ID)` for all messages
3. 窗口宽度变化 → `rerender()` 清空全部缓存
4. 新消息追加时 → `delete(cachedContent, lastMsgID)` 清除最后一条的缓存（因为可能合并）

**渲染在后台 Goroutine 中进行**：

```go
func (m *messagesCmp) SetSession(session session.Session) tea.Cmd {
    m.rendering = true
    return func() tea.Msg {
        m.renderView()           // 在命令函数中同步渲染
        return renderFinishedMsg{} // 完成后发送消息触发 UI 更新
    }
}
```

渲染期间显示 "Loading..." 和 spinner，避免界面冻结。

---

## 四、聊天页面与主应用的交互

### 4.1 消息发送流程

```mermaid
sequenceDiagram
    participant ED as Editor
    participant CP as ChatPage
    participant CA as CoderAgent
    participant MS as MessageService
    participant PS as PubSub
    participant MC as MessagesCmp

    ED->>CP: SendMsg{Text, Attachments}
    CP->>CP: session.ID == "" ? Create Session
    CP->>CA: agent.Run(sessionID, text, attachments...)
    CA->>MS: 创建 User Message
    CA->>MS: 流式生成 Assistant Message
    MS->>PS: pubsub.Event[message.Message]
    PS->>MC: 更新消息列表
    MC->>MC: renderView() + GotoBottom()
```

### 4.2 Session 生命周期

```mermaid
stateDiagram-v2
    [*] --> NoSession: 启动
    NoSession --> ActiveSession: 发送第一条消息 (创建 Session)
    ActiveSession --> ActiveSession: 继续对话
    ActiveSession --> Busy: Agent.Run 中
    Busy --> ActiveSession: Agent 完成
    Busy --> Canceled: 用户按 Esc 取消
    Canceled --> ActiveSession
    ActiveSession --> Cleared: ctrl+n (新建 Session)
    Cleared --> ActiveSession: 发送新消息
```

### 4.3 取消机制

```go
// page/chat.go — Esc 取消
case key.Matches(msg, keyMap.Cancel):
    if p.session.ID != "" {
        p.app.CoderAgent.Cancel(p.session.ID)
        return p, nil
    }
```

取消后消息渲染会收到 `FinishReasonCanceled`，显示 "(canceled)" 标记。

---

## 五、消息列表滚动管理

滚动完全委托给 `bubbles/viewport`，但做了精细的定制：

```go
// list.go — 自定义按键绑定
vp.KeyMap.PageUp = messageKeys.PageUp       // pgup / b
vp.KeyMap.PageDown = messageKeys.PageDown   // pgdown / f
vp.KeyMap.HalfPageUp = messageKeys.HalfPageUp     // ctrl+u
vp.KeyMap.HalfPageDown = messageKeys.HalfPageDown // ctrl+d
```

**防止编辑冲突**：当用户翻阅消息时（PageUp/Down 等按键），这些按键不会传递给编辑器：

```go
// editor.go — 翻页按键不干扰编辑器
if key.Matches(msg, messageKeys.PageUp) || key.Matches(msg, messageKeys.PageDown) ||
    key.Matches(msg, messageKeys.HalfPageUp) || key.Matches(msg, messageKeys.HalfPageDown) {
    return m, nil  // 吞掉按键，不传给 textarea
}
```

---

## 六、附件显示

附件在两个层级显示：

### 6.1 编辑器附件行

在输入框上方水平排列已选附件（`editorCmp.attachmentsContent()`）：

```
📄 photo.jpg  📄 screenshot.pn...
> [输入框]
```

删除模式（`ctrl+r`）：显示索引号，按数字键删除。

### 6.2 消息附件行

在已发送的用户消息下方显示附件（`renderUserMessage`），使用 `BinaryContent()` 获取。

### 6.3 附件限制

- 最大数量：`maxAttachments = 5`
- 最大体积：`maxAttachmentSize = 5MB`
- 支持格式：`.jpg`, `.jpeg`, `.webp`, `.png`
- 模型检查：`model.SupportsAttachments`

---

## 七、工具调用结果的可视化

工具结果渲染是差异化最大的部分，根据工具类型选择不同渲染策略：

| 工具 | 渲染策略 |
|------|----------|
| Bash | Markdown 代码块 (```bash) |
| Edit | Diff 格式化 (`diff.FormatDiff`) |
| View | 按文件扩展名着色的代码块 |
| Write | 写入内容预览 + 文件路径 |
| Fetch | 按格式 (markdown/html/text) 渲染 |
| Task (Agent) | Markdown 渲染，递归渲染子任务 |
| Glob/Grep/LS | 纯文本输出 |

**Diff 渲染示例**（Edit 工具）：
```go
// renderToolResponse
case tools.EditToolName:
    metadata := tools.EditResponseMetadata{}
    json.Unmarshal([]byte(response.Metadata), &metadata)
    formattedDiff, _ := diff.FormatDiff(truncDiff, diff.WithTotalWidth(width))
    return formattedDiff
```

**背景色修复**：所有 Markdown 渲染都经过 `ForceReplaceBackgroundWithLipgloss` 处理，确保渲染结果的背景色与当前主题一致，这是 Markdown 渲染器与 Lipgloss 之间的常见兼容问题的解决方案。

---

## 八、工作指示器（Spinner + 状态文本）

底部的 `working()` 区域显示 Agent 实时状态：

```go
func (m *messagesCmp) working() string {
    task := "Thinking..."
    if hasToolsWithoutResponse(m.messages) {
        task = "Waiting for tool response..."
    } else if hasUnfinishedToolCalls(m.messages) {
        task = "Building tool call..."
    } else if !lastMessage.IsFinished() {
        task = "Generating..."
    }
    return fmt.Sprintf("%s %s", m.spinner.View(), task)
}
```

四种状态精确区分了 Agent 的不同工作阶段：
1. **Thinking**：刚收到用户消息，正在准备响应
2. **Building tool call**：正在构造工具调用参数
3. **Waiting for tool response**：工具已发出，等待结果
4. **Generating**：正在流式生成文本输出

---

## 九、完成信息标记

消息完成时附加模型名 + 耗时：

```go
case message.FinishReasonEndTurn:
    took := formatTimestampDiff(msg.CreatedAt, finishData.Time)
    info = append(info, fmt.Sprintf(" %s (%s)", model.Name, took))
case message.FinishReasonCanceled:
    info = append(info, fmt.Sprintf(" %s (%s)", model.Name, "canceled"))
case message.FinishReasonError:
    info = append(info, fmt.Sprintf(" %s (%s)", model.Name, "error"))
```

耗时格式化为自适应：`< 1s` 显示毫秒，`< 60s` 显示秒，`>= 60s` 显示分钟。

---

## 十、精妙设计分析

### 10.1 渲染缓存 + 宽度感知

缓存 key 不仅包含消息 ID，还包含 `width`。窗口 resize 时自动失效重渲染，避免宽度变化后的布局错乱。

### 10.2 消息流式更新与 GotoBottom 的智能组合

- 新消息 (`CreatedEvent`) → 自动滚底
- 末尾消息更新 (`UpdatedEvent` + ID 匹配) → 自动滚底
- 中间消息更新 → **不滚底**，尊重用户当前滚动位置

这让用户可以在翻阅历史消息的同时，新消息在底部正常追加。

### 10.3 一个 Message 对应多个 uiMessage

Assistant 消息的渲染不是一对一的。一个包含 3 个 ToolCall 的消息会产生 4 个 `uiMessage`（正文 + 3 个工具）。这使得每个部分可以独立缓存、独立渲染。

### 10.4 嵌套渲染（Task 工具的子任务）

`renderToolMessage` 对 `AgentToolName` 类型会递归渲染子任务的消息，使用 `nested=true` 缩进显示，在终端中呈现层次化的任务执行树：

```
Task: Analyze code structure
 └ Bash: find . -name "*.go"
 └ Grep: pattern=test
```

### 10.5 分离的 Container 架构

`layout.Container` 作为装饰器模式，负责 padding 和 border 的管理。内容组件只关心自己的渲染逻辑，尺寸由 Container 在 `SetSize` 时扣除 padding/border 后传入。这使得所有子组件无需关心布局细节。

### 10.6 动态 Sidebar 生命周期

Sidebar 不是常驻组件。仅在 Session 激活时挂载，Session 清除时卸载。这节省了大量内存（不需要维护无数据的 Sidebar 渲染树），也让初始界面更简洁。
