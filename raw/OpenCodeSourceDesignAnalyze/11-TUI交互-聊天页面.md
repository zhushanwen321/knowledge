# 11 - TUI 交互：聊天页面

> 基于 OpenCode 源码深度分析
> 源文件: `internal/tui/page/chat.go`, `internal/tui/components/chat/*.go`

---

## 一、页面架构总览

Chat 页面是用户与 AI Agent 交互的核心界面。整体采用 **SplitPaneLayout 分栏布局**，由三个区域拼合而成：

```mermaid
graph TB
    subgraph "chatPage"
        SPL["SplitPaneLayout"]
        SPL --> |left 70%| LC["Container: messagesCmp"]
        SPL --> |right 30%| RC["Container: sidebarCmp (lazy)"]
        SPL --> |bottom 10%| EC["Container: editorCmp"]
    end

    LC --> |padding 1,1,0,1| ML["messagesCmp"]
    EC --> |border top| ED["editorCmp"]
    RC --> |padding 1,1,1,1| SB["sidebarCmp"]
```

布局由两个比率控制：
- `ratio = 0.7`：水平分割，左侧消息区 70%，右侧 Sidebar 30%
- `verticalRatio = 0.9`：垂直分割，上方内容区 90%，底部编辑器 10%

### 组件层次

```mermaid
graph TD
    CP["chatPage"] --> SPL["SplitPaneLayout"]
    SPL --> LC["Container (left)"]
    SPL --> RC["Container (right, lazy)"]
    SPL --> BC["Container (bottom)"]

    LC --> MS["messagesCmp"]
    MS --> VP["viewport.Model"]
    MS --> SP["spinner.Model"]

    RC --> SB["sidebarCmp"]

    BC --> ED["editorCmp"]
    ED --> TA["textarea.Model"]

    CP --> CD["CompletionDialog (overlay)"]
```

### Container 装饰器

`Container` 是一个装饰器模式的包装层，职责单一：管理 padding 和 border。内容组件只负责自己的渲染逻辑，尺寸由 Container 在 `SetSize` 时扣除 padding/border 后传入。

```go
// container.go — 尺寸计算时自动扣除装饰空间
contentWidth := max(0, width - horizontalSpace)
contentHeight := max(0, height - verticalSpace)
```

每个 Container 在 View() 时将 border/padding 主题色也统一处理（`BorderForeground(t.BorderNormal())`、`Background(t.Background())`），子组件无需感知全局主题色。

---

## 二、Sidebar：会话元信息面板

Sidebar 并非常驻组件。初始状态下右侧面板为空，仅当用户发送第一条消息（自动创建 Session）时才通过 `SetRightPanel()` 挂载，Session 清除时卸载。

```go
// page/chat.go — 首条消息触发 Sidebar 挂载
case chat.SessionSelectedMsg:
    if p.session.ID == "" {
        cmd := p.setSidebar()  // 首次选中 Session 时挂载
    }
```

### Sidebar 渲染内容

Sidebar 垂直排列四个区域：

```mermaid
graph TB
    SB["sidebarCmp.View()"] --> HD["header: logo + repo URL + cwd"]
    SB --> SS["sessionSection: Session Title"]
    SB --> LS["lspsConfigured: LSP 配置列表"]
    SB --> MF["modifiedFiles: 文件变更统计"]
```

**文件变更统计** 是 Sidebar 的核心价值。它通过 `history.Service` 追踪当前 Session 内的文件修改：

- `loadModifiedFiles`：对比每个文件的 `InitialVersion` 与最新版本，调用 `diff.GenerateDiff` 计算增删行数
- `processFileChanges`：增量更新，收到 `pubsub.Event[history.File]` 时只处理变更文件，而非全量重载
- 文件路径去除工作目录前缀，显示为相对路径
- 变更统计用绿色 `+N` / 红色 `-N` 标注

```go
// sidebar.go — 增量处理文件变更
func (m *sidebarCmp) processFileChanges(ctx context.Context, file history.File) {
    if file.Version == history.InitialVersion {
        return
    }
    // 对比 initial 版本，计算 diff
    _, additions, removals := diff.GenerateDiff(initialVersion.Content, file.Content, file.Path)
    // 内容回退到初始版本时自动移除
    if additions == 0 && removals == 0 {
        delete(m.modFiles, displayPath)
    }
}
```

Sidebar 通过 PubSub 订阅 `history.File` 事件实现实时更新，每次处理完事件后返回一个新的订阅命令继续监听，形成事件循环。

---

## 三、消息列表（messagesCmp）

### 数据结构

```go
type messagesCmp struct {
    app           *app.App
    messages      []message.Message      // 数据源：消息列表
    uiMessages    []uiMessage            // 渲染层：UI 消息列表
    cachedContent map[string]cacheItem   // 按消息 ID 缓存渲染结果
    viewport      viewport.Model         // bubbles/viewport 处理滚动
    spinner       spinner.Model          // Agent 工作状态指示器
    currentMsgID  string                 // 当前聚焦的消息 ID
    rendering     bool                   // 后台渲染中标记
}
```

**一对多关系**：一条 `message.Message` 在 UI 层展开为多条 `uiMessage`。例如一条包含 3 个 ToolCall 的 Assistant 消息会产生 4 条 uiMessage（正文 + 3 个工具调用），每条可独立缓存、独立定位。

### 渲染缓存机制

缓存以消息 ID 为 key，存储该消息对应的所有 `uiMessage` 及其渲染时的宽度：

```go
type cacheItem struct {
    width   int           // 渲染时的宽度，用于判断缓存是否失效
    content []uiMessage   // 该消息的所有 UI 渲染结果
}
```

**缓存失效策略**：

| 触发场景 | 失效范围 |
|---------|---------|
| PubSub UpdatedEvent | 仅 `delete(cachedContent, msg.ID)` |
| PubSub CreatedEvent | 删除前一条消息缓存 + 当前消息缓存 |
| 主题切换 `ThemeChangedMsg` | 全量清空（`rerender()`） |
| 窗口宽度变化 `SetSize` | 全量清空（`rerender()`） |
| Session Summary 更新 | 仅删除 Summary 对应消息的缓存 |
| 子任务工具调用更新 | 删除包含该 ToolCall 的父消息缓存 |

缓存命中时直接跳过渲染，将缓存的 `[]uiMessage` 追加到 `uiMessages` 列表。宽度检查保证 resize 后不会使用过期布局。

### 消息列表的三种视图状态

```go
func (m *messagesCmp) View() string {
    if m.rendering {
        // 状态 1：后台加载中 → "Loading..." + spinner
    }
    if len(m.messages) == 0 {
        // 状态 2：空会话 → 初始屏幕（logo + LSP 配置）
    }
    // 状态 3：正常对话 → viewport + working + help
}
```

---

## 四、消息渲染策略

### 4.1 渲染流程

`renderView()` 遍历所有消息，按角色分支渲染：

```mermaid
graph TD
    RV["renderView()"] --> LOOP["遍历 messages"]
    LOOP --> CK{"缓存命中?"}
    CK --> |Yes| APP["追加缓存内容"]
    CK --> |No| ROLE{"msg.Role?"}
    ROLE --> |User| RU["renderUserMessage()"]
    ROLE --> |Assistant| RA["renderAssistantMessage()"]
    RU --> CACHE["写入缓存"]
    RA --> CACHE
    CACHE --> APP
    APP --> SET["viewport.SetContent()"]
```

### 4.2 用户消息渲染

用户消息通过 `renderMessage` 生成，视觉特征：
- 左侧 ThickBorder，颜色为 `Secondary`（与 AI 消息的 `Primary` 区分）
- 内容经 Markdown 渲染器处理
- 底部附加文件附件行（如有）

附件渲染：文件名超过 10 字符截断为前 7 字符 + `...`，使用 `DocumentIcon` 前缀，水平排列。

### 4.3 AI 消息渲染

AI 消息是最复杂的渲染场景，一个 `message.Message` 可能产出多条 `uiMessage`：

```mermaid
graph TD
    RA["renderAssistantMessage()"] --> FIN{"IsFinished?"}
    FIN --> |Yes| INFO["追加完成信息"]
    FIN --> |No| THK

    INFO --> THK{"Has Content?"}
    THK --> |Yes| RC["renderMessage(content)"]
    THK --> |No| TC{"IsThinking?"}
    TC --> |Yes| RT["renderMessage(thinking)"]
    TC --> |No| TOOL

    RC --> TOOL["遍历 ToolCalls"]
    RT --> TOOL
    TOOL --> RTM["renderToolMessage(toolCall)"]
```

**完成信息标记**：消息完成后在底部追加一行信息：

| FinishReason | 显示内容 |
|-------------|---------|
| `EndTurn` | `ModelName (耗时)` — 耗时自适应格式化（ms/s/m） |
| `Canceled` | `ModelName (canceled)` |
| `Error` | `ModelName (error)` |
| `PermissionDenied` | `ModelName (permission denied)` |

特殊状态：当 `content == ""` 且 `finished == true` 且 `reason == EndTurn` 时，显示 `*Finished without output*` 占位文本。

### 4.4 工具调用渲染

工具消息有三种渲染状态：

```mermaid
graph TD
    RTM["renderToolMessage()"] --> FIN{"toolCall.Finished?"}
    FIN --> |No| ACT["工具名 + getToolAction()"]
    ACT --> |例| S1["Bash: Building command..."]

    FIN --> |Yes| RES{"findToolResponse()?"}
    RES --> |nil| WAIT["工具名 + params + Waiting for response..."]
    RES --> |有结果| RTR["renderToolResponse()"]
    RTR --> FULL["工具名 + params + 渲染后的结果"]
```

**工具参数摘要**（`renderToolParams`）：将 JSON 参数反序列化为具体类型，提取关键字段渲染为单行摘要。例如：
- Bash → 命令首行
- Edit/View/Write → 文件路径（去除工作目录前缀）
- Grep → pattern + include + path
- Fetch → URL + format + timeout

`renderParams` 函数处理宽度截断：主参数 + 键值对（`key=value`），超出可用宽度时省略键值对。

**嵌套渲染**：当工具名为 `AgentToolName`（Task）时，递归查询子任务消息并渲染其 ToolCall，使用 `nested=true` 缩进显示（宽度减 3，前缀 ` └ `），形成层次化的任务执行树。

### 4.5 工具结果渲染

`renderToolResponse` 根据工具类型选择不同的渲染策略：

| 工具 | 渲染策略 |
|------|----------|
| Bash | Markdown 代码块（` ```bash `） |
| Edit | `diff.FormatDiff` 格式化 Diff |
| View | 按文件扩展名着色的代码块 |
| Write | 按文件扩展名着色的代码块 |
| Fetch | 按格式参数选择语言标识的代码块 |
| Task | Markdown 渲染 |
| Glob/Grep/LS/Sourcegraph | `TextMuted` 色纯文本 |

**错误处理**：`response.IsError` 时，内容以 `Error:` 前缀 + `t.Error()` 红色渲染，单行截断。

**高度截断**：所有工具结果通过 `truncateHeight(content, 10)` 限制为最多 10 行，防止大型输出撑破布局。

**背景色修复**：所有 Markdown 渲染结果都经过 `ForceReplaceBackgroundWithLipgloss` 处理，确保渲染结果的背景色与当前主题一致。这是 Markdown 渲染器与 Lipgloss 之间的背景色兼容问题的通用解决方案。

---

## 五、流式响应渲染

这是聊天页面最核心的实时更新机制。Agent 的流式输出通过 PubSub 事件系统实时映射到 UI 更新。

### 事件处理链路

```mermaid
sequenceDiagram
    participant Agent as CoderAgent
    participant PS as PubSub
    participant MC as messagesCmp
    participant VP as viewport

    Agent->>PS: CreatedEvent[Message]
    PS->>MC: Update() 收到事件
    MC->>MC: 检查消息是否属于当前 Session
    MC->>MC: delete(cachedContent, lastMsgID)
    MC->>MC: append(messages, newMsg)
    MC->>MC: renderView()
    MC->>VP: SetContent()
    MC->>VP: GotoBottom()

    Agent->>PS: UpdatedEvent[Message] (流式 chunk)
    PS->>MC: Update() 收到事件
    MC->>MC: 替换 messages[i]
    MC->>MC: delete(cachedContent, msg.ID)
    MC->>MC: renderView()
    MC->>VP: SetContent()
    Note over MC,VP: 仅最后一条消息更新时 GotoBottom
```

### CreatedEvent 处理

新消息创建时做三件事：
1. 去重检查（防止重复追加）
2. 清除上一条消息的缓存（因为最后一条消息的渲染可能随新消息到来而变化）
3. 清除 `currentMsgID` 对应的缓存（焦点状态改变）

额外检查：遍历所有已有消息的 ToolCall，若新消息的 `SessionID` 匹配某个 ToolCall.ID，说明是子任务消息，需要重新渲染父消息。

### UpdatedEvent 处理

消息更新时：
1. 在 `messages` 列表中找到对应 ID 的消息并替换
2. 删除该消息的缓存
3. 触发 `renderView()`

### 智能滚动策略

```go
if (msg.Type == pubsub.CreatedEvent) ||
    (msg.Type == pubsub.UpdatedEvent && msg.Payload.ID == m.messages[len(m.messages)-1].ID) {
    m.viewport.GotoBottom()
}
```

- **新消息** → 自动滚底
- **最后一条消息更新** → 自动滚底（流式输出的核心体验）
- **中间消息更新** → 不滚底，尊重用户当前滚动位置

这让用户可以在翻阅历史消息时，不被新消息的更新强制拉回底部。

### 后台渲染（Session 切换时）

切换 Session 时，历史消息可能很多，直接同步渲染会阻塞 UI：

```go
func (m *messagesCmp) SetSession(session session.Session) tea.Cmd {
    m.rendering = true   // 标记渲染中，View() 显示 Loading...
    return func() tea.Msg {
        m.renderView()           // 在 tea.Cmd 中同步渲染
        return renderFinishedMsg{} // 完成后触发 Update
    }
}
```

`rendering = true` 期间，`View()` 返回 "Loading..." + spinner，避免界面冻结。`renderFinishedMsg` 回到 Update 后设置 `rendering = false` 并 `GotoBottom()`。

---

## 六、编辑器组件（editorCmp）

### 核心结构

```go
type editorCmp struct {
    textarea    textarea.Model       // bubbles/textarea
    attachments []message.Attachment // 待发送附件
    deleteMode  bool                 // 附件删除模式
}
```

### 消息发送

发送流程涉及 Session 生命周期管理：

```mermaid
sequenceDiagram
    participant ED as editorCmp
    participant CP as chatPage
    participant AG as CoderAgent

    ED->>ED: Enter/ctrl+s → send()
    ED->>CP: SendMsg{Text, Attachments}
    CP->>CP: session.ID == "" ?
    alt 无 Session
        CP->>CP: app.Sessions.Create()
        CP->>CP: setSidebar()
        CP->>CP: SessionSelectedMsg
    end
    CP->>AG: CoderAgent.Run(sessionID, text, attachments)
```

发送前检查 `CoderAgent.IsSessionBusy()`，Agent 工作中时拒绝发送并弹出警告。

### 换行与发送

编辑器以 Enter 发送消息，用 `\` + Enter 插入换行：

```go
if len(value) > 0 && value[len(value)-1] == '\\' {
    // 末尾是反斜杠 → 去掉反斜杠，插入换行
    m.textarea.SetValue(value[:len(value)-1] + "\n")
} else {
    // 否则发送消息
    return m, m.send()
}
```

### 外部编辑器

`ctrl+e` 打开 `$EDITOR`（默认 nvim）编辑消息。通过 `tea.ExecProcess` 实现，编辑完成后的内容作为 `SendMsg` 发送。

### 附件管理

附件支持添加（`AttachmentAddedMsg`）和删除（`ctrl+r` 进入删除模式）：
- 上限 5 个附件
- 删除模式下显示索引号，按数字键删除对应附件
- `r` 键删除全部附件
- `esc` 退出删除模式

附件在编辑器上方和用户消息下方两处显示，渲染逻辑相同（文件名 > 10 字符截断）。

### 按键隔离

翻页按键（pgup/pgdn/ctrl+u/ctrl+d）在编辑器中被吞掉，不传递给 textarea，避免与消息列表的滚动按键冲突：

```go
if key.Matches(msg, messageKeys.PageUp) || ... {
    return m, nil  // 吞掉按键
}
```

---

## 七、工作状态指示器

消息列表底部始终显示两种信息：Agent 工作状态 + 操作提示。

### Spinner 状态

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
}
```

四种状态精确区分 Agent 工作阶段：

| 状态 | 含义 | 判定条件 |
|------|------|---------|
| Thinking | 准备响应 | 默认（Agent 工作中但无工具调用） |
| Building tool call | 构造工具参数 | 存在 `Finished=false` 的 ToolCall |
| Waiting for tool response | 等待工具执行结果 | 存在 `Finished=true` 但无对应 ToolResult 的 ToolCall |
| Generating | 流式文本输出 | 最后一条消息未完成 |

### 操作提示

- Agent 空闲时：`press enter to send, write \ and enter to add a new line`
- Agent 工作时：`press esc to exit cancel`

---

## 八、Session 生命周期管理

```mermaid
stateDiagram-v2
    [*] --> Empty: 启动
    Empty --> Active: 首次发送消息 (创建 Session + 挂载 Sidebar)
    Active --> Busy: CoderAgent.Run()
    Busy --> Active: Agent 完成
    Busy --> Canceled: Esc 取消
    Canceled --> Active
    Active --> Empty: ctrl+n (清除 Session + 卸载 Sidebar)
    Empty --> Active: 发送新消息
```

关键转换：
- **Empty → Active**：`sendMessage()` 中检测 `session.ID == ""` 时自动创建 Session，同时挂载 Sidebar 并广播 `SessionSelectedMsg`
- **Active → Empty**：`ctrl+n` 触发清除，返回 `SessionClearedMsg`，消息列表清空，Sidebar 卸载
- **Busy → Canceled**：`Esc` 调用 `CoderAgent.Cancel(sessionID)`，消息渲染收到 `FinishReasonCanceled` 显示 "(canceled)" 标记

---

## 九、自动补全对话框

编辑器输入 `@` 触发文件/文件夹路径补全。CompletionDialog 以 overlay 形式覆盖在编辑器上方：

```go
// page/chat.go — overlay 定位
overlay := p.completionDialog.View()
layoutView = layout.PlaceOverlay(
    0,
    layoutHeight - editorHeight - lipgloss.Height(overlay),
    overlay,
    layoutView,
    false,
)
```

选中补全项后，搜索文本被替换为完整路径。Enter 键在补全对话框打开时不转发给编辑器。

---

## 十、设计精妙之处与局限

### 精妙之处

**1. 渲染缓存的宽度感知**

缓存 key 包含消息 ID + 渲染宽度。窗口 resize 时全部失效重渲染，避免宽度变化后的布局错乱。PubSub 更新时仅失效单条消息，平衡性能与正确性。

**2. 一对多的消息展开**

一条 Assistant 消息展开为多条 uiMessage，每条可独立缓存。这使得：
- 工具调用结果返回时只需重渲染该工具调用，正文缓存不受影响
- 每条 uiMessage 有独立的 position 和 height，支持精确定位

**3. Container 装饰器隔离布局关注点**

`layout.Container` 管理 padding/border/border-color，子组件只接收扣除后的净尺寸。主题色在 Container 层统一应用，子组件的渲染逻辑与主题解耦。

**4. 嵌套渲染递归处理子任务**

Task 工具的子消息通过 `messagesService.List(ctx, toolCall.ID)` 查询，递归渲染形成缩进的执行树。宽度逐层递减 3 字符（` └ ` 前缀），在终端中呈现清晰的层次关系。

**5. 增量式 Sidebar 文件变更追踪**

Sidebar 不是每次全量重算文件 diff，而是通过 PubSub 订阅 `history.File` 事件，仅处理变更的单个文件。文件内容回退到初始版本时自动从变更列表移除。

### 局限

**1. 渲染在主 goroutine同步执行**

`renderView()` 在 `Update()` 中同步调用，当消息量大时（切换 Session 加载历史）会阻塞 Bubble Tea 的事件循环。虽然有 `SetSession` 的后台渲染缓解，但 PubSub 更新触发的 `renderView()` 仍然是同步的。

**2. 缓存粒度基于消息 ID**

一个 Assistant 消息的所有 uiMessage 共享同一个缓存 key。当某个 ToolCall 更新时（子任务消息到达），必须删除整个 Assistant 消息的缓存重渲染所有 uiMessage，包括未变化的正文和其他工具调用。

**3. 滚动策略的边界情况**

智能滚动基于 `m.messages[len(m.messages)-1].ID` 判断是否是最后一条消息。如果中间消息被更新（例如历史 Session 的工具结果延迟到达），且该消息恰好与最后一条 ID 相同（理论上不会发生但代码未防御），会触发不必要的滚底。

**4. Sidebar 的 findInitialVersion 全量扫描**

`findInitialVersion` 每次调用 `ListBySession` 获取该 Session 的所有文件版本来查找初始版本。当 Session 文件操作频繁时，这个查询可能返回大量数据。
