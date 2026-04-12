# TUI 交互 - 主框架与页面路由

## 架构总览

OpenCode 的 TUI 层基于 Bubble Tea 框架构建，采用 Elm 架构的 Model-Update-View 三元组。整体结构分为四层：

```text
appModel（根 Model，消息路由中枢）
  ├── page 层（ChatPage / LogsPage，各自持有 layout）
  │     └── layout 层（SplitPaneLayout 管理面板划分）
  │           └── Container（装饰器，为组件添加边距/边框/尺寸管理）
  │                 └── component 层（Messages / Editor / Sidebar 等业务组件）
  ├── dialog 层（10 种覆盖式对话框，挂在 appModel 上）
  └── core 层（StatusBar，始终固定在底部）
```

核心源文件：`internal/tui/tui.go`（约 965 行）

---

## Bubble Tea Elm 架构的应用

Elm 架构的核心循环是：

```text
Model（状态）──View──> 渲染输出
  ^                        |
  |                        v
  +──── Update <─── Message（事件）
```

Bubble Tea 将此模式引入 Go：每个 UI 组件实现 `tea.Model` 接口（`Init`/`Update`/`View`），事件以 `tea.Msg` 接口类型传递，副作用通过 `tea.Cmd`（返回 `tea.Msg` 的函数）表达。

OpenCode 选择 Bubble Tea 的工程考量：

1. **类型安全**：Go 的 type switch 天然适配 Elm 的消息判别，每种事件是独立类型，编译器保证处理路径完整
2. **组件嵌套**：每个 `tea.Model` 可以持有子 `tea.Model`，通过组合构建复杂界面
3. **异步不阻塞**：`tea.Cmd` 是返回 `tea.Msg` 的函数，由框架调度执行，不阻塞 UI 主循环
4. **Charm 生态**：Lipgloss（样式）、Bubbles（基础组件）提供终端 UI 的基础设施

---

## appModel 结构体分析

`appModel` 是整个 TUI 的根 Model，承担三个职责：页面路由、对话框管理、消息分发。

```go
type appModel struct {
    width, height   int
    currentPage     page.PageID
    previousPage    page.PageID
    pages           map[page.PageID]tea.Model
    loadedPages     map[page.PageID]bool
    status          core.StatusCmp
    app             *app.App
    selectedSession session.Session

    // 10 个对话框，每个有 show 标志 + 组件实例
    showPermissions   bool;  permissions    dialog.PermissionDialogCmp
    showHelp          bool;  help           dialog.HelpCmp
    showQuit          bool;  quit           dialog.QuitDialog
    showSessionDialog bool;  sessionDialog  dialog.SessionDialog
    showCommandDialog bool;  commandDialog  dialog.CommandDialog
    showModelDialog   bool;  modelDialog    dialog.ModelDialog
    showInitDialog    bool;  initDialog     dialog.InitDialogCmp
    showFilepicker    bool;  filepicker     dialog.FilepickerCmp
    showThemeDialog   bool;  themeDialog    dialog.ThemeDialog
    showMultiArgumentsDialog bool; multiArgumentsDialog dialog.MultiArgumentsDialogCmp

    isCompacting      bool
    compactingMessage string
}
```

设计要点：

- **页面与对话框分离**：页面（pages map）是持久化的，对话框（show 标志）是瞬时状态
- **app 字段**：持有后端服务引用（Sessions、Messages、CoderAgent、Permissions），是 TUI 与业务层的桥梁
- **selectedSession**：跟踪当前活跃会话，多个组件需要此信息（状态栏显示 token、自动压缩判断等）
- **loadedPages**：懒加载追踪，记录哪些页面已执行过 `Init()`

---

## 页面路由系统

### PageID 与页面注册

```go
// internal/tui/page/page.go
type PageID string

type PageChangeMsg struct {
    ID PageID
}

// 两个页面常量
var ChatPage PageID = "chat"
var LogsPage PageID = "logs"
```

页面在 `New()` 构造时注册到 `pages` map：

```go
pages: map[page.PageID]tea.Model{
    page.ChatPage: page.NewChatPage(app),
    page.LogsPage: page.NewLogsPage(),
},
```

页面切换通过 `PageChangeMsg` 触发，任何子组件都可以发出此消息请求跳转：

```go
case page.PageChangeMsg:
    return a, a.moveToPage(msg.ID)
```

### moveToPage 的切换逻辑

```go
func (a *appModel) moveToPage(pageID page.PageID) tea.Cmd {
    // 1. 忙时锁定：Agent 工作中禁止切换
    if a.app.CoderAgent.IsBusy() {
        return util.ReportWarn("Agent is busy, please wait...")
    }

    var cmds []tea.Cmd
    // 2. 懒加载：首次访问才 Init
    if _, ok := a.loadedPages[pageID]; !ok {
        cmd := a.pages[pageID].Init()
        cmds = append(cmds, cmd)
        a.loadedPages[pageID] = true
    }
    // 3. 状态转移
    a.previousPage = a.currentPage
    a.currentPage = pageID
    // 4. 尺寸同步：通过接口检测，非侵入式
    if sizable, ok := a.pages[a.currentPage].(layout.Sizeable); ok {
        cmd := sizable.SetSize(a.width, a.height)
        cmds = append(cmds, cmd)
    }
    return tea.Batch(cmds...)
}
```

三个关键设计决策：

1. **忙时锁定**：Agent 正在工作时阻止页面切换，避免会话状态竞争（Agent 回调更新的是旧页面的组件）
2. **懒加载**：LogsPage 直到用户按 `Ctrl+L` 才初始化，减少启动开销
3. **接口检测替代继承**：通过 `layout.Sizeable` 接口检查是否需要尺寸同步，页面不需要继承任何基类

### 页面切换流程

```mermaid
stateDiagram-v2
    [*] --> ChatPage : 启动
    ChatPage --> LogsPage : Ctrl+L
    LogsPage --> ChatPage : Esc / q / Backspace

    state ChatPage {
        [*] --> Normal
        Normal --> DialogActive : 快捷键触发
        DialogActive --> Normal : Esc / 确认
    }
```

快捷键 `Esc` 在 LogsPage 中触发 `moveToPage(ChatPage)`，在 ChatPage 中关闭当前对话框。这种上下文相关的行为通过 `returnKey` 的匹配逻辑实现：先检查是否在 LogsPage，再逐一关闭对话框。

---

## 布局管理

布局系统由三个层次组成，从外到内依次是 SplitPaneLayout、Container、业务组件。

### SplitPaneLayout（分割面板）

`internal/tui/layout/split.go`

支持三个面板区域（左/右/下），通过比例控制尺寸分配：

```go
type splitPaneLayout struct {
    width, height   int
    ratio           float64   // 左右分割比，默认 0.7（70% 给左面板）
    verticalRatio   float64   // 上下分割比，默认 0.9（90% 给上区域）

    leftPanel   Container     // 消息列表
    rightPanel  Container     // 侧边栏（动态挂载）
    bottomPanel Container     // 编辑器
}
```

SetSize 的尺寸分配逻辑：

```go
// 上区域高度 = 总高度 * verticalRatio（默认 90%）
// 底部高度 = 总高度 - 上区域高度
// 左面板宽度 = 总宽度 * ratio（默认 70%）
// 右面板宽度 = 总宽度 - 左面板宽度
// 底部面板宽度 = 总宽度（跨越整行）
```

渲染时的布局拼装：

```text
┌──────────────────────┬─────────────┐
│   左面板 70%         │ 右面板 30%   │  90% 高度
│   （消息列表）       │ （侧边栏）   │
├──────────────────────┴─────────────┤
│         底部面板 100%              │  10% 高度
│         （编辑器）                  │
└────────────────────────────────────┘
```

右面板是可选的，ChatPage 初始只设置左面板和底部面板。当用户选中会话后，通过 `SetRightPanel` 动态挂载侧边栏，通过 `ClearRightPanel` 卸载。

### Container（装饰器容器）

`internal/tui/layout/container.go`

Container 是装饰器模式的实现，为任意 `tea.Model` 添加边距（padding）和边框（border），并自动管理尺寸扣除：

```go
func (c *container) SetSize(width, height int) tea.Cmd {
    c.width = width
    c.height = height
    if sizeable, ok := c.content.(Sizeable); ok {
        horizontalSpace := c.paddingLeft + c.paddingRight
        if c.borderLeft { horizontalSpace++ }
        if c.borderRight { horizontalSpace++ }
        verticalSpace := c.paddingTop + c.paddingBottom
        if c.borderTop { verticalSpace++ }
        if c.borderBottom { verticalSpace++ }
        contentWidth := max(0, width-horizontalSpace)
        contentHeight := max(0, height-verticalSpace)
        return sizeable.SetSize(contentWidth, contentHeight)
    }
    return nil
}
```

Container 在 View 时用 Lipgloss 样式渲染边框和边距，内部组件的 View 输出作为内容填入。使用 Option 模式创建：

```go
container := layout.NewContainer(
    chat.NewEditorCmp(app),
    layout.WithBorder(true, false, false, false),  // 仅顶部边框
)
```

### PlaceOverlay（浮层叠加）

`internal/tui/layout/overlay.go`

所有对话框通过 `PlaceOverlay` 函数在视图上叠加半透明浮层。实现原理是逐行合并前景（对话框）和背景（页面内容）的 ANSI 字符串。

阴影效果通过在对话框下方先叠加一层 `░` 字符（深色背景）实现：

```go
shadowchar := lipgloss.NewStyle().
    Background(t.BackgroundDarker()).
    Foreground(t.Background()).
    Render("░")
```

---

## Init/Update/View 生命周期

### Init：批量初始化

```go
func (a appModel) Init() tea.Cmd {
    var cmds []tea.Cmd
    cmd := a.pages[a.currentPage].Init()   // 只初始化当前页（ChatPage）
    a.loadedPages[a.currentPage] = true
    cmds = append(cmds, cmd)
    cmd = a.status.Init()                   // 状态栏
    cmds = append(cmds, cmd)
    // ... 初始化所有对话框组件（quit, help, sessionDialog 等）
    // 检查是否需要显示初始化引导对话框
    cmds = append(cmds, func() tea.Msg {
        shouldShow, _ := config.ShouldShowInitDialog()
        return dialog.ShowInitDialogMsg{Show: shouldShow}
    })
    return tea.Batch(cmds...)
}
```

Init 阶段的特殊处理：
- 对话框组件全部初始化，但 show 标志全部为 false，只有 `ShowInitDialogMsg` 可能触发首个对话框
- LogsPage 不在此初始化，留到首次切换时懒加载

### Update：三层消息分发

Update 方法是整个 TUI 最核心的方法（约 480 行），消息分发遵循三层策略。

**第一层：全局消息**（type switch 直接处理）

| 消息类型 | 处理方式 |
|---------|---------|
| `tea.WindowSizeMsg` | 同步所有组件尺寸，高度减 1 留给状态栏 |
| `util.InfoMsg` | 转发到 StatusBar |
| `pubsub.Event[logging.LogMessage]` | 根据 level 转换为 InfoMsg 发到 StatusBar |
| `pubsub.Event[permission.PermissionRequest]` | 设置 showPermissions=true |
| `pubsub.Event[agent.AgentEvent]` | 处理 Agent 完成事件、自动压缩判断 |
| `page.PageChangeMsg` | 调用 moveToPage |
| `dialog.*Msg`（各种关闭消息） | 设置 show 标志为 false |
| `chat.SessionSelectedMsg` | 更新 selectedSession |
| `pubsub.Event[session.Session]` | 更新 selectedSession（若 ID 匹配） |
| `dialog.ModelSelectedMsg` | 调用 Agent.Update 切换模型 |
| `dialog.CommandSelectedMsg` | 执行命令 Handler |

**第二层：快捷键处理**（KeyMsg switch）

全局快捷键在此匹配，包括：
- `Ctrl+C`：切换退出确认对话框
- `Ctrl+S`：打开会话切换
- `Ctrl+K`：打开命令面板
- `Ctrl+O`：打开模型选择
- `Ctrl+L`：切换到日志页
- `Ctrl+F`：切换文件选择器
- `Ctrl+T`：切换主题
- `Ctrl+?`/`Ctrl+H`：切换帮助
- `Esc`：上下文相关的关闭/返回操作

每个快捷键触发前都会检查其他对话框是否打开，防止冲突。

**第三层：对话框拦截 + 页面默认下发**

```go
// 逐个检查对话框，按优先级顺序
if a.showFilepicker {
    f, cmd := a.filepicker.Update(msg)
    // ...
    if _, ok := msg.(tea.KeyMsg); ok {
        return a, tea.Batch(cmds...)  // 拦截键盘消息
    }
}
// ... 其他对话框同理 ...

// 最终，消息下发到当前页面
a.pages[a.currentPage], cmd = a.pages[a.currentPage].Update(msg)
```

关键设计：**只拦截 `tea.KeyMsg`，其他消息类型（如 WindowSizeMsg）穿透到页面层**。这确保了即使对话框打开，底层组件仍能响应窗口大小变化等系统事件。

### View：Overlay 堆叠

View 方法的渲染顺序：

1. 渲染当前页面视图
2. 追加状态栏（底部）
3. 逐个检查 show 标志，打开的对话框通过 `PlaceOverlay` 居中叠加

```go
func (a appModel) View() string {
    components := []string{a.pages[a.currentPage].View()}
    components = append(components, a.status.View())
    appView := lipgloss.JoinVertical(lipgloss.Top, components...)

    if a.showPermissions {
        overlay := a.permissions.View()
        row := lipgloss.Height(appView)/2 - lipgloss.Height(overlay)/2
        col := lipgloss.Width(appView)/2 - lipgloss.Width(overlay)/2
        appView = layout.PlaceOverlay(col, row, overlay, appView, true)
    }
    // ... 其他对话框同理 ...
    return appView
}
```

每个 Overlay 都独立计算居中位置。如果多个对话框同时打开（理论上不应该），后检查的会覆盖在先检查的上面。实际运行中，快捷键处理逻辑保证了互斥。

---

## 事件订阅：pubsub 到 Bubble Tea 的桥接

这是 OpenCode TUI 与后端服务通信的核心机制。Bubble Tea 本身没有内置订阅系统，OpenCode 通过一个独立的事件桥接层将 pubsub 事件注入 Bubble Tea 的消息循环。

### 桥接架构

```mermaid
graph LR
    subgraph 后端服务
        A1[Sessions]
        A2[Messages]
        A3[Permissions]
        A4[CoderAgent]
        A5[Logging]
    end

    subgraph 桥接层
        B[setupSubscriptions]
        C[统一 tea.Msg channel]
    end

    subgraph Bubble Tea
        D[goroutine: ch -> program.Send]
        E[appModel.Update]
    end

    A1 --> B; A2 --> B; A3 --> B; A4 --> B; A5 --> B
    B --> C
    C --> D
    D -->|program.Send| E
```

### setupSubscriptions 实现

在 `cmd/root.go` 中，TUI 启动前建立订阅：

```go
func setupSubscriptions(app *app.App, parentCtx context.Context) (chan tea.Msg, func()) {
    ch := make(chan tea.Msg, 100)
    ctx, cancel := context.WithCancel(parentCtx)

    setupSubscriber(ctx, &wg, "logging",    logging.Subscribe,         ch)
    setupSubscriber(ctx, &wg, "sessions",   app.Sessions.Subscribe,    ch)
    setupSubscriber(ctx, &wg, "messages",   app.Messages.Subscribe,    ch)
    setupSubscriber(ctx, &wg, "permissions",app.Permissions.Subscribe, ch)
    setupSubscriber(ctx, &wg, "coderAgent", app.CoderAgent.Subscribe,  ch)
    // ...
}
```

每个 `setupSubscriber` 启动一个 goroutine：
1. 调用服务的 `Subscribe(ctx)` 获取 `<-chan pubsub.Event[T]`
2. 循环读取事件，转换为 `tea.Msg`（因为 `pubsub.Event[T]` 实现了 `tea.Msg` 接口）
3. 写入统一的 `ch` channel

另一个 goroutine 从 `ch` 读取并通过 `program.Send(msg)` 注入 Bubble Tea 的事件循环。

**设计考量**：
- 统一 channel（buffer=100）简化了消息路由，所有后端事件汇聚到同一个入口
- `program.Send` 是线程安全的，将外部事件安全地注入 Bubble Tea 的单线程 Update 循环
- 写入有 2 秒超时保护：如果 Bubble Tea 处理太慢，丢弃消息并记录警告，避免阻塞发布者
- context 取消时，所有 goroutine 优雅退出

### pubsub.Event 的类型分发

`pubsub.Event[T]` 是泛型结构体，不同 T 产生不同的 Go 类型。在 `appModel.Update` 的 type switch 中，每种类型命中不同分支：

```go
case pubsub.Event[permission.PermissionRequest]:  // 显示权限对话框
case pubsub.Event[agent.AgentEvent]:              // 处理 Agent 状态变化
case pubsub.Event[session.Session]:               // 更新会话信息
case pubsub.Event[logging.LogMessage]:            // 状态栏通知
```

Go 泛型 + type switch 的组合使得事件分发既类型安全又高效——编译器保证每种事件类型都被处理，运行时无需类型断言。

---

## 状态管理

### appModel 的状态字段分类

| 类别 | 字段 | 说明 |
|------|------|------|
| 布局 | width, height | 终端窗口尺寸 |
| 路由 | currentPage, previousPage, pages, loadedPages | 页面导航 |
| 会话 | selectedSession | 当前活跃会话 |
| 对话框 | 10 个 showXxx 标志 | 对话框可见性 |
| 压缩 | isCompacting, compactingMessage | 上下文压缩状态 |
| 后端 | app | 服务引用 |

### 状态更新策略

Bubble Tea 的 Elm 架构要求状态不可变更新：`Update` 方法接收值接收者 `appModel`（非指针），修改后返回新实例。但 OpenCode 实际使用指针接收者的惯用法——`New()` 返回 `*appModel`，方法内通过指针修改字段。

这意味着每次 Update 调用中：
- 局部变量 `a` 是 appModel 的副本（因为方法签名是值接收者）
- 但 `a.pages` map 中的值是 `tea.Model` 接口，内含指针
- 修改 map 内容（如 `a.pages[a.currentPage], cmd = ...`）实际上更新了原 map

对话框组件的更新模式是固定的：

```go
if a.showQuit {
    q, quitCmd := a.quit.Update(msg)
    a.quit = q.(dialog.QuitDialog)      // 类型断言回具体类型
    cmds = append(cmds, quitCmd)
}
```

这种模式在 Update 中出现了 10 次（每个对话框一次），有明显的重复代码，但好处是逻辑清晰、容易追踪每个对话框的处理路径。

---

## 命令系统

### 内置命令注册

命令通过 `RegisterCommand` 注册，每个命令是一个 `dialog.Command` 结构体：

```go
model.RegisterCommand(dialog.Command{
    ID:          "init",
    Title:       "Initialize Project",
    Description: "Create/Update the OpenCode.md memory file",
    Handler: func(cmd dialog.Command) tea.Cmd {
        return tea.Batch(util.CmdHandler(chat.SendMsg{Text: prompt}))
    },
})
```

Handler 返回 `tea.Cmd` 而非直接执行操作，保持了 Elm 架构的单向数据流：Handler 只是描述"要做什么"，由 Bubble Tea 调度执行。

### 自定义命令加载

通过 `dialog.LoadCustomCommands()` 从文件系统加载用户自定义命令，支持带命名参数的模板命令。参数替换使用简单的字符串替换：

```go
for name, value := range msg.Args {
    placeholder := "$" + name
    content = strings.ReplaceAll(content, placeholder, value)
}
```

### 命令执行链路

```mermaid
sequenceDiagram
    participant U as 用户
    participant TUI as appModel
    participant CD as CommandDialog
    participant AD as ArgsDialog
    participant Chat as ChatPage
    participant Agent as CoderAgent

    U->>TUI: Ctrl+K
    TUI->>CD: 显示命令列表
    U->>CD: 选择命令
    CD->>TUI: CommandSelectedMsg

    alt 命令有命名参数
        TUI->>AD: ShowMultiArgumentsDialogMsg
        U->>AD: 填写参数
        AD->>TUI: CloseMultiArgumentsDialogMsg(submit=true)
        TUI->>TUI: 替换 $VAR 占位符
        TUI->>Chat: CommandRunCustomMsg
    else 无参数
        TUI->>Chat: CommandSelectedMsg (Handler)
    end

    Chat->>Agent: Run(session, text)
```

### util.CmdHandler 工具函数

```go
func CmdHandler(msg tea.Msg) tea.Cmd {
    return func() tea.Msg { return msg }
}
```

将同步消息包装为 `tea.Cmd`，在需要将消息排入下一轮 Update 循环时使用。这避免了在当前 Update 中直接递归处理，保持 Elm 的单消息处理语义。

---

## Overlay 模式

所有对话框都通过 show 标志 + `PlaceOverlay` 实现。对话框本身是独立的 `tea.Model`，挂在 `appModel` 上而非页面内部。

### 对话框清单

| 对话框 | 触发 | 导航方式 |
|--------|------|---------|
| QuitDialog | Ctrl+C | Y/N 确认 |
| HelpDialog | Ctrl+? | 只读展示快捷键 |
| SessionDialog | Ctrl+S | j/k 上下选择 |
| CommandDialog | Ctrl+K | j/k 上下选择 |
| ModelDialog | Ctrl+O | j/k 上下 + h/l 切换提供商 |
| ThemeDialog | Ctrl+T | j/k 上下选择 |
| InitDialog | 首次启动自动 | 确认/跳过 |
| Filepicker | Ctrl+F | 文件浏览器 |
| PermissionDialog | Agent 请求权限时自动 | a/s/d 操作 |
| MultiArgumentsDialog | 命令需要参数时 | 表单填写 |

### 互斥机制

快捷键处理逻辑保证了对话框的互斥——打开一个新对话框前会关闭其他已打开的对话框：

```go
case key.Matches(msg, keys.Quit):
    a.showQuit = !a.showQuit
    if a.showHelp { a.showHelp = false }
    if a.showSessionDialog { a.showSessionDialog = false }
    // ... 关闭其他所有对话框 ...
```

PermissionDialog 是唯一的例外——它由后端事件触发而非快捷键，但 Update 中它的拦截优先级在快捷键处理之后，所以用户仍可用 Esc 关闭。

### 页面内部的 Overlay

ChatPage 自己也管理一个 Overlay——CompletionDialog（`@` 触发的文件/目录补全）。这个对话框不在 appModel 层，而是 ChatPage 内部处理：

```go
func (p *chatPage) View() string {
    layoutView := p.layout.View()
    if p.showCompletionDialog {
        // 在编辑器位置上方叠加补全列表
        layoutView = layout.PlaceOverlay(
            0,
            layoutHeight-editorHeight-lipgloss.Height(overlay),
            overlay,
            layoutView,
            false,  // 无阴影
        )
    }
    return layoutView
}
```

这是两级 Overlay 的设计：appModel 管理全局对话框，页面管理自己的局部浮层。

---

## 状态栏组件

`internal/tui/components/core/status.go`

状态栏是固定在底部的水平信息带，高度 1 行，由 appModel 预留（`msg.Height -= 1`）。

布局从右到左拼装：

```text
[ctrl+? help] [Context: 110K, Cost: $0.50] [状态消息/空白] [E 3 W 1] [Claude Sonnet]
```

| 区域 | 内容 | 宽度 |
|------|------|------|
| 最右 | 当前模型名 | 固定 |
| 右中 | LSP 诊断计数 | 固定 |
| 中间 | 状态消息（info/warn/error） | 剩余空间 |
| 左中 | Token 用量 + 费用 | 固定 |
| 最左 | 帮助提示 | 固定 |

状态消息有 TTL 机制（默认 10 秒），通过 `tea.Tick` 实现自动清除：

```go
func (m statusCmp) clearMessageCmd(ttl time.Duration) tea.Cmd {
    return tea.Tick(ttl, func(time.Time) tea.Msg {
        return util.ClearStatusMsg{}
    })
}
```

Token 超过上下文窗口 80% 时显示警告色并标注百分比。

---

## 接口体系

`internal/tui/layout/layout.go` 定义了三个核心接口：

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

Container 接口组合了这三个：

```go
type Container interface {
    tea.Model
    Sizeable
    Bindings
}
```

这种小接口设计让组件只需实现需要的接口，不需要实现完整的"组件基类"。SplitPaneLayout 通过类型断言检测子组件是否实现了 `Bindings`，仅在实现时才收集快捷键。

### KeyMapToSlice：反射提取快捷键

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

通过反射从 struct 中提取所有 `key.Binding` 字段。这样添加新快捷键只需在 struct 中新增字段，不需要手动维护列表。HelpDialog 利用此函数动态收集当前页面和对话框的所有快捷键。

---

## 与后端的交互

TUI 通过 `app.App` 实例与后端服务交互，主要调用点：

| 操作 | 调用方式 | 位置 |
|------|---------|------|
| Agent 运行 | `app.CoderAgent.Run(ctx, sessionID, text)` | ChatPage.sendMessage |
| Agent 取消 | `app.CoderAgent.Cancel(sessionID)` | ChatPage (Esc 键) |
| Agent 状态 | `app.CoderAgent.IsBusy()` | moveToPage, 快捷键 |
| 模型切换 | `app.CoderAgent.Update(agentType, modelID)` | appModel (ModelSelectedMsg) |
| 会话创建 | `app.Sessions.Create(ctx, title)` | ChatPage.sendMessage |
| 会话列表 | `app.Sessions.List(ctx)` | appModel (Ctrl+S) |
| 权限授予 | `app.Permissions.Grant(permission)` | appModel (PermissionResponseMsg) |
| 权限拒绝 | `app.Permissions.Deny(permission)` | appModel (PermissionResponseMsg) |
| 上下文压缩 | `app.CoderAgent.Summarize(ctx, sessionID)` | appModel (startCompactSessionMsg) |

交互模式分两种：
- **同步调用**：直接在 Update 中调用服务方法（如 `Sessions.List`），结果立即使用
- **异步事件**：通过 pubsub 订阅接收后端推送（如 Agent 完成事件、权限请求）

### 自动压缩触发

当 Agent 完成响应且 token 使用量超过上下文窗口 95% 时，自动触发压缩：

```go
if payload.Done && payload.Type == agent.AgentEventTypeResponse {
    tokens := a.selectedSession.CompletionTokens + a.selectedSession.PromptTokens
    if tokens >= int64(float64(contextWindow)*0.95) && config.Get().AutoCompact {
        return a, util.CmdHandler(startCompactSessionMsg{})
    }
}
```

95% 阈值是工程平衡点——最大化利用上下文窗口，同时留出 buffer 应对边界情况。

---

## 非交互模式

`app.RunNonInteractive` 在用户提供 prompt 参数时跳过 TUI，直接在终端执行：

1. 创建新 Session（标题截取 prompt 前 100 字符）
2. 自动批准所有权限请求（`AutoApproveSession`）
3. 调用 `CoderAgent.Run` 并等待完成
4. 输出结果到 stdout（支持 markdown/json/plain 格式）

非交互模式与 TUI 模式共享同一个 `app.App` 实例和所有服务，只是不启动 Bubble Tea。

---

## 设计精妙之处

### 1. pubsub 桥接层的解耦

后端服务完全不知道 TUI 的存在——它们只发布 pubsub 事件。桥接层（`setupSubscriptions`）是一个独立的中间层，将 Go channel 事件转换为 `tea.Msg` 并注入 Bubble Tea。这种设计意味着：
- 同一个后端可以同时服务 TUI 和非交互模式
- TUI 可以被替换为其他前端而不影响后端

### 2. 对话框的 KeyMsg 拦截策略

只拦截 `tea.KeyMsg` 而非所有消息，保证 `WindowSizeMsg` 等系统事件始终能到达底层组件。这避免了"打开对话框后调整终端大小导致布局错乱"的常见问题。

### 3. 懒加载 + 接口检测

页面首次访问才初始化，且通过接口检测决定是否需要尺寸同步。避免了"所有页面启动时都初始化"的开销，同时不要求页面实现特定基类。

### 4. util.CmdHandler 的延迟处理

将同步消息包装为 `tea.Cmd` 排入下一轮 Update，避免了在当前 Update 中直接修改状态导致的逻辑复杂度。

## 局限

### 1. Update 方法过长

`appModel.Update` 约 480 行，包含所有消息类型处理、所有快捷键匹配、所有对话框拦截。随着功能增长，这个方法会持续膨胀。可以将消息分发提取为独立方法（如 `handleGlobalMsg`、`handleKeyMsg`），或引入消息中间件模式。

### 2. 对话框管理重复

10 个对话框的拦截逻辑几乎相同（检查 show 标志 -> Update -> 拦截 KeyMsg），但每个都是独立的代码块。可以抽象为一个 `overlayManager` 统一管理。View 方法中 Overlay 叠加的居中计算也有 10 份重复代码。

### 3. 单向状态同步

`selectedSession` 在 appModel 层更新后，需要通过 pubsub 事件或消息传递同步到 ChatPage、StatusBar 等组件。状态变更的传播路径不够显式——需要追踪多个 case 分支才能理解完整的状态流。
