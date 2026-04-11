# OpenCode TUI 交互 - TUI 主框架深度分析

## 架构总览

OpenCode 的 TUI 层建立在 **Bubble Tea** 框架之上——一个将 Elm 架构引入终端的 Go 库。整个 TUI 系统由四个层次组成：

```
appModel (TUI 主框架)
  ├── page 层（ChatPage / LogsPage）
  │     ├── layout 层（Container / SplitPaneLayout）
  │     │     └── component 层（Messages / Editor / Sidebar / ...）
  │     └── dialog 层（各种弹窗组件）
  └── core 层（StatusBar）
```

核心源文件：`/Users/zhushanwen/GitApp/opencode-ai/internal/tui/tui.go`

## Bubble Tea Elm 架构的应用

Bubble Tea 遵循 Elm 架构的三个核心概念：

```
Model（状态） --View--> UI
  ^                      |
  |                      v
  +-- Update <-- Message
```

OpenCode 的 `appModel` 是根 Model，其 Update 方法处理全局消息并分发给子组件：

```go
func (a appModel) Update(msg tea.Msg) (tea.Model, tea.Cmd) {
    var cmds []tea.Cmd
    // 1. 全局快捷键处理（quit, sessions, commands, models, theme...）
    // 2. 对话框优先级路由（filepicker > quit > permissions > session > command > model > init > theme）
    // 3. 消息下发到当前页面
    a.pages[a.currentPage], cmd = a.pages[a.currentPage].Update(msg)
    return a, tea.Batch(cmds...)
}
```

### 设计决策：为什么选择 Bubble Tea？

1. **类型安全**：Go 的强类型系统与 Elm 架构天然契合——每种消息都是独立类型，编译器确保处理完整性
2. **组合性**：每个组件都是独立的 `tea.Model`，可嵌套组合
3. **命令系统**：`tea.Cmd` 天然支持异步操作（网络请求、文件 I/O）而不阻塞 UI
4. **终端生态成熟**：Charm 生态（Bubble Tea + Lipgloss + Bubbles）提供了丰富的基础组件

## 页面状态机设计

OpenCode 使用**页面 ID + 懒加载**的状态机模式管理多页面导航：

```go
type appModel struct {
    currentPage     page.PageID
    previousPage    page.PageID
    pages           map[page.PageID]tea.Model
    loadedPages     map[page.PageID]bool   // 懒加载追踪
}
```

### 页面切换流程

```mermaid
stateDiagram-v2
    [*] --> ChatPage
    ChatPage --> LogsPage: Ctrl+L
    LogsPage --> ChatPage: Esc / q / Backspace
    
    state ChatPage {
        [*] --> Normal
        Normal --> DialogOverlay: 快捷键触发
        DialogOverlay --> Normal: Esc / 确认
        
        state DialogOverlay {
            QuitDialog
            PermissionDialog
            SessionDialog
            CommandDialog
            ModelDialog
            ThemeDialog
            InitDialog
            Filepicker
            MultiArgumentsDialog
        }
    }
    
    state LogsPage {
        [*] --> Table
        Table --> Details: 选择行
    }
```

### 页面切换的原子操作

`moveToPage` 方法封装了完整的页面切换逻辑：

```go
func (a *appModel) moveToPage(pageID page.PageID) tea.Cmd {
    if a.app.CoderAgent.IsBusy() {
        return util.ReportWarn("Agent is busy, please wait...")
    }
    
    var cmds []tea.Cmd
    // 1. 懒加载：首次访问时调用 Init()
    if _, ok := a.loadedPages[pageID]; !ok {
        cmd := a.pages[pageID].Init()
        cmds = append(cmds, cmd)
        a.loadedPages[pageID] = true
    }
    // 2. 状态转移
    a.previousPage = a.currentPage
    a.currentPage = pageID
    // 3. 尺寸同步
    if sizable, ok := a.pages[a.currentPage].(layout.Sizeable); ok {
        cmd := sizable.SetSize(a.width, a.height)
        cmds = append(cmds, cmd)
    }
    return tea.Batch(cmds...)
}
```

**设计精妙之处**：
- **忙时锁定**：当 Agent 正在工作时禁止页面切换，避免状态竞争
- **懒加载**：页面首次访问才初始化，减少启动开销
- **接口检测**：通过 `layout.Sizeable` 接口检查决定是否需要尺寸同步，零侵入

## 消息路由机制

这是 OpenCode TUI 最核心的设计。消息路由遵循**分层优先级**策略：

```mermaid
graph TD
    A[tea.Msg 到达] --> B{特殊消息类型?}
    B -->|tea.WindowSizeMsg| C[全局尺寸同步]
    B -->|util.InfoMsg| D[状态栏消息]
    B -->|pubsub.Event| E{事件类型?}
    E -->|logging.LogMessage| D
    E -->|permission.PermissionRequest| F[显示权限对话框]
    E -->|agent.AgentEvent| G[Agent 事件处理]
    E -->|session.Session| H[会话更新]
    B -->|page.PageChangeMsg| I[页面切换]
    B -->|dialog.*Msg| J[对话框状态更新]
    B -->|tea.KeyMsg| K[快捷键匹配]
    
    K --> L{对话框打开?}
    L -->|是| M[消息路由到对话框]
    L -->|否| N[消息路由到当前页面]
    
    M --> O{是否 KeyMsg?}
    O -->|是| P[阻塞下发, 只给对话框]
    O -->|否| Q[继续下发, 所有组件]
    
    N --> R[页面处理]
    R --> S[layout 处理]
    S --> T[子组件处理]
```

### 消息分发的三层策略

**第一层：全局消息处理**

在 `switch msg.(type)` 中直接处理的消息类型：
- `tea.WindowSizeMsg`：同步所有组件尺寸
- `util.InfoMsg`：状态栏通知
- `pubsub.Event[logging.LogMessage]`：日志级别消息分发
- `pubsub.Event[permission.PermissionRequest]`：权限请求拦截
- `page.PageChangeMsg`：页面导航
- 各种对话框关闭消息

**第二层：对话框拦截（仅 KeyMsg）**

```go
if a.showFilepicker {
    // ... 更新 filepicker
    if _, ok := msg.(tea.KeyMsg); ok {
        return a, tea.Batch(cmds...)  // 拦截！不再下发
    }
}
```

关键设计：**只拦截 `tea.KeyMsg`，放行其他消息类型**。这意味着即使是对话框打开时，`WindowSizeMsg`、`InfoMsg` 等依然能到达底层组件。

**第三层：页面默认下发**

所有未被上层消费的消息最终到达当前页面：

```go
a.pages[a.currentPage], cmd = a.pages[a.currentPage].Update(msg)
```

### 权限请求的异步处理

权限请求通过 pub/sub 机制从 Agent 层推送到 TUI 层：

```go
case pubsub.Event[permission.PermissionRequest]:
    a.showPermissions = true
    return a, a.permissions.SetPermissions(msg.Payload)
```

这是一个典型的**反向控制流**：不是 TUI 主动轮询权限状态，而是 Agent 主动推送请求。这种设计的优势：
- **零延迟**：权限请求立即显示，无需轮询
- **解耦**：Agent 不需要知道 TUI 的存在，只需发布事件
- **线程安全**：pub/sub 确保消息在 Bubble Tea 的单线程事件循环中处理

## 布局策略

OpenCode 实现了三层布局抽象：

### 1. Container（容器包装器）

`/Users/zhushanwen/GitApp/opencode-ai/internal/tui/layout/container.go`

Container 是一个装饰器模式组件，为任意 `tea.Model` 添加边距、边框和尺寸管理：

```go
type Container interface {
    tea.Model
    Sizeable
    Bindings
}

// Option 模式创建容器
container := layout.NewContainer(
    chat.NewMessagesCmp(app),
    layout.WithPadding(1, 1, 0, 1),
    layout.WithBorder(true, false, false, false),
)
```

**精妙设计**：Container 在 `SetSize` 时自动扣除边框和边距，确保内部组件获得正确尺寸：

```go
func (c *container) SetSize(width, height int) tea.Cmd {
    horizontalSpace := c.paddingLeft + c.paddingRight
    if c.borderLeft { horizontalSpace++ }
    if c.borderRight { horizontalSpace++ }
    
    verticalSpace := c.paddingTop + c.paddingBottom
    if c.borderTop { verticalSpace++ }
    if c.borderBottom { verticalSpace++ }
    
    contentWidth := max(0, width - horizontalSpace)
    contentHeight := max(0, height - verticalSpace)
    return sizeable.SetSize(contentWidth, contentHeight)
}
```

### 2. SplitPaneLayout（分割面板）

`/Users/zhushanwen/GitApp/opencode-ai/internal/tui/layout/split.go`

支持三个面板区域（左/右/下），使用比例控制布局：

```go
type splitPaneLayout struct {
    ratio         float64   // 左右分割比例，默认 0.7
    verticalRatio float64   // 上下分割比例，默认 0.9
    
    rightPanel  Container
    leftPanel   Container
    bottomPanel Container
}
```

聊天页面的布局正是用这个实现的：

```go
layout.NewSplitPane(
    layout.WithLeftPanel(messagesContainer),   // 消息列表（70% 宽度）
    layout.WithBottomPanel(editorContainer),   // 编辑器（10% 高度）
)
```

当右侧面板被设置时（会话侧边栏）：

```
┌─────────────────────────────────────────┐
│  左侧(消息) 70%  │  右侧(侧边栏) 30%     │  90% 高度
├─────────────────────────────────────────┤
│           底部(编辑器) 100%              │  10% 高度
└─────────────────────────────────────────┘
```

### 3. PlaceOverlay（浮层叠加）

`/Users/zhushanwen/GitApp/opencode-ai/internal/tui/layout/overlay.go`

所有对话框都通过 `PlaceOverlay` 函数居中显示：

```go
appView = layout.PlaceOverlay(
    col,  // x = 宽度/2 - overlay宽度/2
    row,  // y = 高度/2 - overlay高度/2
    overlay,
    appView,
    true,  // 显示阴影效果
)
```

Overlay 实现的精妙之处：
- 基于 ANSI 转义码操作，直接修改字符串中的背景色序列
- 阴影效果通过 `░` 字符 + 深色背景实现
- 自动裁剪超出边界的浮层内容

## 对话系统

OpenCode 有 9 种对话框，每个都是独立的 `tea.Model`：

| 对话框 | 触发方式 | 快捷键导航 |
|--------|----------|------------|
| QuitDialog | Ctrl+C | Y/N |
| HelpDialog | Ctrl+? | - |
| SessionDialog | Ctrl+S | j/k/↑/↓ |
| CommandDialog | Ctrl+K | j/k/↑/↓ |
| ModelDialog | Ctrl+O | j/k/h/l/↑/↓/←/→ |
| ThemeDialog | Ctrl+T | j/k/↑/↓ |
| InitDialog | 首次启动 | - |
| Filepicker | Ctrl+F | 文件浏览器 |
| PermissionDialog | 自动触发 | a/s/d/←/→ |
| MultiArgumentsDialog | 命令参数 | 表单填写 |

### ModelDialog 的双轴导航

模型选择对话框实现了**二维导航**——垂直方向选择模型，水平方向切换提供商：

```go
func (m *modelDialogCmp) switchProvider(offset int) {
    newOffset := m.hScrollOffset + offset
    if newOffset < 0 {
        newOffset = len(m.availableProviders) - 1  // 循环到末尾
    }
    if newOffset >= len(m.availableProviders) {
        newOffset = 0  // 循环到开头
    }
    m.hScrollOffset = newOffset
    m.provider = m.availableProviders[m.hScrollOffset]
    m.setupModelsForProvider(m.provider)
}
```

### PermissionDialog 的自适应尺寸

权限对话框根据工具类型动态调整大小：

```go
switch p.permission.ToolName {
case tools.BashToolName:
    p.width  = int(float64(width) * 0.4)   // 命令较短，窄窗口即可
    p.height = int(float64(height) * 0.3)
case tools.EditToolName:
    p.width  = int(float64(width) * 0.8)   // diff 较长，需要大窗口
    p.height = int(float64(height) * 0.8)
case tools.WriteToolName:
    p.width  = int(float64(width) * 0.8)
    p.height = int(float64(height) * 0.8)
}
```

**设计考量**：编辑/写入操作需要展示 diff 内容，因此分配 80% 屏幕空间；而 Bash 命令通常较短，30% 高度足够。

## 命令处理流程

### 自定义命令执行链路

```mermaid
sequenceDiagram
    participant User
    participant TUI as appModel
    participant CmdDialog as CommandDialog
    participant ArgsDialog as MultiArgumentsDialog
    participant Chat as ChatPage
    participant Agent as CoderAgent
    
    User->>TUI: Ctrl+K
    TUI->>CmdDialog: 显示命令列表
    User->>CmdDialog: 选择命令
    CmdDialog->>TUI: CommandSelectedMsg
    
    alt 命令有命名参数
        TUI->>ArgsDialog: 显示参数表单
        User->>ArgsDialog: 填写参数
        ArgsDialog->>TUI: CloseMultiArgumentsMsg(submit=true)
        TUI->>TUI: 替换 $VAR 占位符
        TUI->>Chat: CommandRunCustomMsg
    else 无参数
        TUI->>Chat: CommandSelectedMsg
    end
    
    Chat->>Agent: Run(session, text)
    Agent-->>User: 执行结果
```

### 命名参数替换机制

```go
case dialog.CloseMultiArgumentsDialogMsg:
    if msg.Submit {
        content := msg.Content
        // 简单的字符串替换：$NAME -> value
        for name, value := range msg.Args {
            placeholder := "$" + name
            content = strings.ReplaceAll(content, placeholder, value)
        }
        return a, util.CmdHandler(dialog.CommandRunCustomMsg{
            Content: content,
            Args:    msg.Args,
        })
    }
```

这种设计简单直接，但也存在局限——无法处理嵌套引用或条件逻辑。对于 AI prompt 场景来说足够用了。

## 状态栏组件

状态栏 (`core.StatusCmp`) 是水平排列的信息带：

```
[ctrl+? help] [Context: 110K, Cost: $0.50] [⚠ LSP 初始化中...] [Claude 4 Sonnet]
```

布局策略是**从右到左**拼装，中间区域分配剩余空间给状态消息：

```go
func (m statusCmp) View() string {
    // 从右向左组装
    status += getHelpWidget()                    // 最右
    status += tokenInfoStyle.Render(tokens)      // token 信息
    status += m.projectDiagnostics()             // LSP 诊断
    status += m.model()                          // 当前模型
    
    // 中间剩余空间给状态消息
    availableWidth = totalWidth - help - model - diagnostics - tokens
    status = statusMessages + status             // 消息在左边
}
```

## 页面内部：ChatPage 分析

`/Users/zhushanwen/GitApp/opencode-ai/internal/tui/page/chat.go`

ChatPage 是一个复合组件，内部也是三层布局：

```go
func NewChatPage(app *app.App) tea.Model {
    messagesContainer := layout.NewContainer(
        chat.NewMessagesCmp(app),       // 消息渲染
        layout.WithPadding(1, 1, 0, 1),
    )
    editorContainer := layout.NewContainer(
        chat.NewEditorCmp(app),         // 输入编辑器
        layout.WithBorder(true, false, false, false),
    )
    return &chatPage{
        layout: layout.NewSplitPane(
            layout.WithLeftPanel(messagesContainer),    // 上: 消息区
            layout.WithBottomPanel(editorContainer),    // 下: 编辑区
        ),
    }
}
```

### 侧边栏的动态挂载

会话侧边栏在选中会话后动态挂载到右侧面板：

```go
func (p *chatPage) setSidebar() tea.Cmd {
    sidebarContainer := layout.NewContainer(
        chat.NewSidebarCmp(p.session, p.app.History),
        layout.WithPadding(1, 1, 1, 1),
    )
    return tea.Batch(
        p.layout.SetRightPanel(sidebarContainer),  // 动态添加
        sidebarContainer.Init(),
    )
}

func (p *chatPage) clearSidebar() tea.Cmd {
    return p.layout.ClearRightPanel()  // 动态移除
}
```

这种**运行时动态挂载/卸载面板**的设计使得同一套布局代码可以适配不同场景（有/无侧边栏）。

### 自动压缩触发

ChatPage 通过监听 Agent 事件实现自动上下文压缩：

```go
case pubsub.Event[agent.AgentEvent]:
    if payload.Done && payload.Type == agent.AgentEventTypeResponse {
        model := a.app.CoderAgent.Model()
        contextWindow := model.ContextWindow
        tokens := a.selectedSession.CompletionTokens + a.selectedSession.PromptTokens
        if (tokens >= int64(float64(contextWindow)*0.95)) && config.Get().AutoCompact {
            return a, util.CmdHandler(startCompactSessionMsg{})
        }
    }
```

阈值设为 95% 是一个工程上的平衡点——既最大化利用上下文，又留有 5% 的 buffer 应对边界情况。

## 精妙设计分析

### 1. 接口隔离

通过定义小而精的接口，实现组件间的松耦合：

```go
type Sizeable interface {
    SetSize(width, height int) tea.Cmd
    GetSize() (int, int)
}

type Bindings interface {
    BindingKeys() []key.Binding
}

type Focusable interface {
    Focus() tea.Cmd
    Blur() tea.Cmd
    IsFocused() bool
}
```

每个组件只需实现需要的接口，不需要实现完整的"组件基类"。

### 2. 反射提取快捷键

`KeyMapToSlice` 使用反射从 struct 中提取所有 `key.Binding` 字段：

```go
func KeyMapToSlice(t any) (bindings []key.Binding) {
    typ := reflect.TypeOf(t)
    for i := range typ.NumField() {
        v := reflect.ValueOf(t).Field(i)
        bindings = append(bindings, v.Interface().(key.Binding))
    }
    return
}
```

避免了手动维护快捷键列表，添加新快捷键只需在 struct 中新增字段。

### 3. 消息类型即协议

所有组件间通信都通过类型化消息完成：

```go
type SendMsg struct {
    Text        string
    Attachments []message.Attachment
}

type SessionSelectedMsg struct {
    session.Session
}

type CommandRunCustomMsg struct {
    Content string
    Args    map[string]string
}
```

这种设计使数据流可追踪、可调试，且编译期保证类型安全。

### 4. 命令注册模式

内置命令通过 `RegisterCommand` 注册到主框架：

```go
model.RegisterCommand(dialog.Command{
    ID:    "init",
    Title: "Initialize Project",
    Handler: func(cmd dialog.Command) tea.Cmd {
        return tea.Batch(util.CmdHandler(chat.SendMsg{
            Text: prompt,
        }))
    },
})
```

Handler 返回 `tea.Cmd` 而非直接执行，保持了 Elm 架构的单向数据流。

### 5. 外部编辑器集成

`Ctrl+E` 打开用户配置的编辑器（`$EDITOR` 环境变量），通过 `tea.ExecProcess` 运行外部进程：

```go
func (m *editorCmp) openEditor() tea.Cmd {
    editor := os.Getenv("EDITOR")
    if editor == "" { editor = "nvim" }
    
    tmpfile, _ := os.CreateTemp("", "msg_*.md")
    c := exec.Command(editor, tmpfile.Name())
    return tea.ExecProcess(c, func(err error) tea.Msg {
        content, _ := os.ReadFile(tmpfile.Name())
        return SendMsg{Text: string(content)}
    })
}
```

关键设计：使用临时文件作为桥梁，外部编辑器完成后自动读取内容并发送消息。整个过程不阻塞 TUI 事件循环。
