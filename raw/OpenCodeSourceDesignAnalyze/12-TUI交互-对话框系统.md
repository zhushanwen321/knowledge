# 12 - TUI 交互：对话框系统

> 基于 OpenCode 源码深度分析
> 源文件: `internal/tui/components/dialog/*.go`, `internal/tui/tui.go`

---

## 一、对话框体系总览

OpenCode 的对话框系统是一个**模态覆盖（Modal Overlay）** 架构，由顶层 `appModel` 统一管理，通过布尔标志控制显示状态，通过 `PlaceOverlay` 实现居中渲染。

```mermaid
graph TB
    subgraph "appModel (tui.go)"
        AM["appModel"]
        AM --> |showQuit| QD["QuitDialog"]
        AM --> |showPermissions| PD["PermissionDialog"]
        AM --> |showHelp| HD["HelpDialog"]
        AM --> |showSessionDialog| SD["SessionDialog"]
        AM --> |showCommandDialog| CMD["CommandDialog"]
        AM --> |showModelDialog| MD["ModelDialog"]
        AM --> |showFilepicker| FP["FilePickerDialog"]
        AM --> |showThemeDialog| TD["ThemeDialog"]
        AM --> |showInitDialog| ID["InitDialog"]
        AM --> |showMultiArgumentsDialog| MAD["MultiArgumentsDialog"]
    end

    subgraph "Overlay System"
        PO["PlaceOverlay"]
        PO --> |shadow=true| BG["░░░ Shadow Background"]
        PO --> |center| FG["Dialog Content"]
    end

    AM --> PO
```

---

## 二、9 种对话框一览

| # | 对话框 | 触发快捷键 | 核心功能 |
|---|--------|-----------|---------|
| 1 | **QuitDialog** | `ctrl+c` | 退出确认（Yes/No） |
| 2 | **HelpDialog** | `ctrl+h` / `ctrl+_` | 键盘快捷键帮助 |
| 3 | **PermissionDialog** | 自动弹出 | 工具权限请求（Allow/Deny） |
| 4 | **SessionDialog** | `ctrl+s` | Session 切换列表 |
| 5 | **CommandDialog** | `ctrl+k` | 自定义命令选择器 |
| 6 | **ModelDialog** | `ctrl+o` | 模型选择（双轴导航） |
| 7 | **FilePickerDialog** | `ctrl+f` | 文件选择与附件上传 |
| 8 | **ThemeDialog** | `ctrl+t` | 主题切换 |
| 9 | **InitDialog** | 首次启动 | 项目初始化确认 |
| 10 | **MultiArgumentsDialog** | 自动弹出 | 多参数命令输入 |
| 11 | **CompletionDialog** | `@` | 自动补全（内联） |

> 注：CompletionDialog 由 ChatPage 内部管理（非 appModel），属于内联补全而非模态覆盖。

---

## 三、对话框通用模式

### 3.1 接口约定

所有对话框实现两个核心接口：

```go
// layout.Bindings — 声明按键绑定
type Bindings interface {
    BindingKeys() []key.Binding
}

// tea.Model — Bubble Tea 标准模型
type Model interface {
    Init() tea.Cmd
    Update(msg tea.Msg) (tea.Model, tea.Cmd)
    View() string
}
```

**设计洞察**：通过 `BindingKeys()` 方法，对话框可以自动将其按键绑定注册到全局 Help 系统。当对话框打开时，`appModel.View()` 会调用 `a.permissions.BindingKeys()` 并将其追加到帮助面板中。

### 3.2 通用渲染模板

所有对话框共享相同的视觉结构：

```
┌─────────────────────────────┐
│  Title (Primary, Bold)      │
│                             │
│  Content                    │
│  ...                        │
│                             │
│  [Button1]  [Button2]       │
└─────────────────────────────┘
```

```go
// 典型对话框 View 模式（以 SessionDialog 为例）
func (s *sessionDialogCmp) View() string {
    t := theme.CurrentTheme()
    baseStyle := styles.BaseStyle()

    // 1. 标题
    title := baseStyle.
        Foreground(t.Primary()).Bold(true).
        Width(maxWidth).Padding(0, 1).
        Render("Switch Session")

    // 2. 内容区
    content := lipgloss.JoinVertical(lipgloss.Left,
        title,
        baseStyle.Width(maxWidth).Render(""),   // 空行分隔
        baseStyle.Width(maxWidth).Render(list),  // 列表内容
        baseStyle.Width(maxWidth).Render(""),    // 空行分隔
    )

    // 3. 带圆角边框的外壳
    return baseStyle.Padding(1, 2).
        Border(lipgloss.RoundedBorder()).
        BorderForeground(t.TextMuted()).
        Width(lipgloss.Width(content) + 4).
        Render(content)
}
```

**一致性保证**：`maxWidth = max(30, min(calculated, width-15))` 确保对话框既不会过窄（最小 30），也不会超出屏幕。

### 3.3 模态消息传递

对话框通过发送**关闭消息**通知上层关闭：

```go
// 各对话框定义的关闭消息
type CloseQuitMsg struct{}
type CloseSessionDialogMsg struct{}
type CloseCommandDialogMsg struct{}
type CloseModelDialogMsg struct{}
type CloseThemeDialogMsg struct{}
type CloseInitDialogMsg struct{ Initialize bool }
```

通过 `util.CmdHandler(msg)` 发送，上层在 `switch msg.(type)` 中处理：

```go
case dialog.CloseQuitMsg:
    a.showQuit = false
    return a, nil
```

---

## 四、对话框的堆叠与管理

### 4.1 优先级栈

对话框的显示优先级由 `appModel.Update` 中的 `if` 链隐式定义。**排在越后面的对话框优先级越高**（越晚的 `if` 会覆盖前面的拦截逻辑）：

```go
// 消息拦截链（从上到下，优先级递增）
if a.showMultiArgumentsDialog { ... }  // 最高优先级
if a.showFilepicker { ... }
if a.showQuit { ... }
if a.showPermissions { ... }
if a.showSessionDialog { ... }
if a.showCommandDialog { ... }
if a.showModelDialog { ... }
if a.showInitDialog { ... }
if a.showThemeDialog { ... }
```

### 4.2 按键拦截策略

每个对话框在 `Update` 中对 `tea.KeyMsg` 做**独占处理**：

```go
if a.showQuit {
    q, quitCmd := a.quit.Update(msg)
    a.quit = q.(dialog.QuitDialog)
    cmds = append(cmds, quitCmd)
    // 仅拦截 KeyMsg，其他消息继续下发
    if _, ok := msg.(tea.KeyMsg); ok {
        return a, tea.Batch(cmds...)  // 拦截，不传递给页面
    }
}
```

**关键设计**：只拦截 `tea.KeyMsg`，不拦截 `tea.WindowSizeMsg` 等系统消息。这意味着即使对话框打开，窗口 resize 事件仍然能传递给底层页面。

### 4.3 对话框互斥关系

某些按键会主动关闭其他对话框：

```go
case key.Matches(msg, keys.Quit):  // ctrl+c
    a.showQuit = !a.showQuit
    if a.showHelp { a.showHelp = false }
    if a.showSessionDialog { a.showSessionDialog = false }
    if a.showCommandDialog { a.showCommandDialog = false }
    if a.showFilepicker { a.showFilepicker = false }
    if a.showModelDialog { a.showModelDialog = false }
    if a.showMultiArgumentsDialog { a.showMultiArgumentsDialog = false }
    return a, nil
```

### 4.4 居中叠加渲染

所有对话框通过统一的 `PlaceOverlay` 居中放置，带半透明阴影背景：

```go
// tui.go — View 中每个对话框的渲染
if a.showQuit {
    overlay := a.quit.View()
    row := lipgloss.Height(appView) / 2 - lipgloss.Height(overlay) / 2
    col := lipgloss.Width(appView) / 2 - lipgloss.Width(overlay) / 2
    appView = layout.PlaceOverlay(col, row, overlay, appView, true)
}
```

`shadow=true` 参数会生成 `░░░` 字符组成的半透明遮罩，模拟 GUI 中的模态遮罩效果。

---

## 五、键盘导航系统

### 5.1 统一的 hjkl + 方向键支持

列表型对话框统一支持双套导航：

```go
// SessionDialog 的按键映射
var sessionKeys = sessionKeyMap{
    Up:    key.NewBinding(key.WithKeys("up"), key.WithHelp("↑", "previous session")),
    Down:  key.NewBinding(key.WithKeys("down"), key.WithHelp("↓", "next session")),
    J:     key.NewBinding(key.WithKeys("j"), key.WithHelp("j", "next session")),
    K:     key.NewBinding(key.WithKeys("k"), key.WithHelp("k", "previous session")),
    Enter: key.NewBinding(key.WithKeys("enter"), key.WithHelp("enter", "select session")),
    Escape: key.NewBinding(key.WithKeys("esc"), key.WithHelp("esc", "close")),
}

// Update 中同时匹配两套
case key.Matches(msg, sessionKeys.Up) || key.Matches(msg, sessionKeys.K):
    if s.selectedIdx > 0 { s.selectedIdx-- }
case key.Matches(msg, sessionKeys.Down) || key.Matches(msg, sessionKeys.J):
    if s.selectedIdx < len(s.sessions)-1 { s.selectedIdx++ }
```

### 5.2 按键设计模式对照表

| 对话框 | 上 | 下 | 左 | 右 | 确认 | 取消 |
|--------|---|---|---|---|------|------|
| Quit | - | - | ←/→ | ←/→ | Enter/space | - |
| Help | - | - | - | - | - | Esc |
| Permission | - | - | ←/→ | ←/→ | Enter/space | - |
| Session | ↑/k | ↓/j | - | - | Enter | Esc |
| Command | ↑/k | ↓/j | - | - | Enter | Esc |
| Model | ↑/k | ↓/j | ←/h | →/l | Enter | Esc |
| Theme | ↑/k | ↓/j | - | - | Enter | Esc |
| Init | - | - | ←/→/Tab | ←/→/Tab | Enter | Esc |
| FilePicker | ↑/k | ↓/j | ←/h | →/l | Enter | Esc |
| MultiArgs | - | - | - | - | Enter | Esc |

**模式总结**：
- 简单列表（Session/Command/Theme）：只需要 ↑↓/jk
- 二维导航（Model）：需要 ↑↓jk + ←→hl
- 按钮选择（Quit/Permission/Init）：需要 ←→/Tab 切换选项
- 文件浏览（FilePicker）：完整的 hjkl 四向导航

---

## 六、各对话框详细设计

### 6.1 QuitDialog — 最简单的确认对话框

```mermaid
stateDiagram-v2
    [*] --> YesSelected: 默认
    YesSelected --> NoSelected: ←/→/Tab
    NoSelected --> YesSelected: ←/→/Tab
    YesSelected --> Quit: Enter/y
    NoSelected --> Close: Enter/n
    YesSelected --> Close: Esc/n
```

**安全设计**：默认选中 "No"（`selectedNo: true`），防止误操作。

### 6.2 PermissionDialog — 最复杂的对话框

这个对话框承载了 AI 安全的核心机制——工具权限控制。

```mermaid
graph TB
    subgraph "PermissionDialog"
        HDR["Header: Tool + Path 信息"]
        BODY["内容区 (Viewport)"]
        BTN["Buttons: Allow / AllowSession / Deny"]
    end

    BODY --> BASH["Bash: 命令预览"]
    BODY --> EDIT["Edit: Diff 预览"]
    BODY --> WRITE["Write: 内容预览"]
    BODY --> FETCH["Fetch: URL 预览"]
    BODY --> DEFAULT["Default: 描述文本"]
```

**核心特性**：

1. **自适应尺寸**：根据工具类型动态调整对话框大小

```go
func (p *permissionDialogCmp) SetSize() tea.Cmd {
    switch p.permission.ToolName {
    case tools.BashToolName:
        p.width = int(float64(p.windowSize.Width) * 0.4)  // 40% 宽
        p.height = int(float64(p.windowSize.Height) * 0.3) // 30% 高
    case tools.EditToolName:
        p.width = int(float64(p.windowSize.Width) * 0.8)  // 80% 宽
        p.height = int(float64(p.windowSize.Height) * 0.8) // 80% 高
    case tools.WriteToolName:
        p.width = int(float64(p.windowSize.Width) * 0.8)
        p.height = int(float64(p.windowSize.Height) * 0.8)
    case tools.FetchToolName:
        p.width = int(float64(p.windowSize.Width) * 0.4)
        p.height = int(float64(p.windowSize.Height) * 0.3)
    default:
        p.width = int(float64(p.windowSize.Width) * 0.7)
        p.height = int(float64(p.windowSize.Height) * 0.5)
    }
}
```

2. **Diff/Markdown 缓存**：每个 Permission 请求的渲染结果按 ID 缓存，避免重复计算。

```go
func (c *permissionDialogCmp) GetOrSetDiff(key string, generator func() (string, error)) string {
    if cached, ok := c.diffCache[key]; ok {
        return cached
    }
    content, err := generator()
    c.diffCache[key] = content
    return content
}
```

3. **三按钮导航**：支持 6 种按键方式（←/→/Tab 切换 + a/s/d 快捷键 + Enter/space 确认）

### 6.3 ModelDialog — 双轴导航

ModelDialog 是唯一实现**二维导航**的对话框：
- **纵轴**：模型列表（↑↓/jk）
- **横轴**：Provider 切换（←→/hl）

```mermaid
graph LR
    subgraph "Provider 轴 (横向)"
        P1["OpenAI"] --> P2["Anthropic"] --> P3["Google"] --> P1
    end

    subgraph "Model 轴 (纵向)"
        M1["gpt-4o"] --> M2["gpt-4o-mini"] --> M3["o1"] --> M4["o3"]
    end

    P1 -.controls.-> M1
    P2 -.controls.-> M2
```

```go
// 切换 Provider
func (m *modelDialogCmp) switchProvider(offset int) {
    newOffset := m.hScrollOffset + offset
    if newOffset < 0 { newOffset = len(m.availableProviders) - 1 }  // 循环
    if newOffset >= len(m.availableProviders) { newOffset = 0 }
    m.hScrollOffset = newOffset
    m.provider = m.availableProviders[m.hScrollOffset]
    m.setupModelsForProvider(m.provider)
}
```

**滚动指示器**：四维箭头显示当前位置

```go
func (m *modelDialogCmp) getScrollIndicators(maxWidth int) string {
    // 纵向指示
    if m.scrollOffset > 0 { indicator += "↑ " }
    if m.scrollOffset+numVisibleModels < len(m.models) { indicator += "↓ " }
    // 横向指示
    if m.hScrollPossible {
        if m.hScrollOffset > 0 { indicator = "← " + indicator }
        if m.hScrollOffset < len(m.availableProviders)-1 { indicator += "→" }
    }
}
```

**排序策略**：
- Provider 按**流行度排序**（`models.ProviderPopularity`）
- 模型按**逆字母顺序**排序（"如果 LLM 命名一致，最新版会排在前面"）

### 6.4 CommandDialog — 自定义命令选择器

基于 `SimpleList[Command]` 构建，命令从三个目录加载：

```
$XDG_CONFIG_HOME/opencode/commands/    (user:)
~/.opencode/commands/                   (user:)
$DATA_DIR/commands/                     (project:)
```

**命名参数替换**：命令模板中的 `$NAME` 被自动识别，弹出 `MultiArgumentsDialog`：

```go
// custom_commands.go
var namedArgPattern = regexp.MustCompile(`\$([A-Z][A-Z0-9_]*)`)

matches := namedArgPattern.FindAllStringSubmatch(commandContent, -1)
if len(matches) > 0 {
    return util.CmdHandler(ShowMultiArgumentsDialogMsg{
        CommandID: cmd.ID,
        Content:   commandContent,
        ArgNames:  argNames,
    })
}
```

### 6.5 FilePickerDialog — 文件浏览器 + 图片预览

最复杂的对话框之一，实现了完整的文件浏览体验：

```mermaid
graph TB
    subgraph "FilePickerDialog"
        CWD["路径输入栏 (textinput)"]
        LIST["文件列表 (20 行可见)"]
        PREV["预览面板 (viewport)"]
    end

    LIST --> |选择图片| PREV
    LIST --> |进入目录| LIST
    LIST --> |返回上级| LIST
    CWD --> |手动输入路径| LIST
```

**导航栈实现**：

```go
type DirNode struct {
    parent    *DirNode
    child     *DirNode
    directory string
}
type stack []int  // 存储每层的 cursor 位置

func (s stack) Push(v int) stack { return append(s, v) }
func (s stack) Pop() (stack, int) {
    l := len(s)
    return s[:l-1], s[l-1]
}
```

**图片预览**：异步加载，选中图片时后台生成预览

```go
func (f *filepickerCmp) getCurrentFileBelowCursor() {
    if !dir.IsDir() && isExtSupported(filename) {
        go func() {
            imageString, err := image.ImagePreview(f.viewport.Width-4, fullPath)
            if err != nil {
                f.viewport.SetContent("Preview unavailable")
                return
            }
            f.viewport.SetContent(imageString)
        }()
    }
}
```

**文件过滤**：
- 只显示目录和特定扩展名（`.jpg`, `.jpeg`, `.webp`, `.png`）
- 隐藏文件默认排除
- 目录优先于文件排序

### 6.6 HelpDialog — 动态帮助面板

唯一不预定义的对话框，按键绑定由调用方动态注入：

```go
func (h *helpCmp) SetBindings(k []key.Binding) {
    h.keys = k
}
```

**去重算法**：反向遍历，保留首次出现的绑定

```go
func removeDuplicateBindings(bindings []key.Binding) []key.Binding {
    seen := make(map[string]struct{})
    result := make([]key.Binding, 0, len(bindings))
    for i := len(bindings) - 1; i >= 0; i-- {  // 反向遍历
        b := bindings[i]
        k := strings.Join(b.Keys(), " ")
        if _, ok := seen[k]; ok { continue }
        seen[k] = struct{}{}
        result = append([]key.Binding{b}, result...)  // 插入到头部保持顺序
    }
    return result
}
```

**多列布局**：按键和描述分两列显示，超过行数自动换列

```go
for i := 0; i < len(bindings); i += rows {  // rows = 10
    var keys []string
    var descs []string
    for j := i; j < min(i+rows, len(bindings)); j++ {
        keys = append(keys, helpKeyStyle.Render(bindings[j].Help().Key))
        descs = append(descs, helpDescStyle.Render(bindings[j].Help().Desc))
    }
    pair := lipgloss.JoinHorizontal(lipgloss.Top, keys, descs)
    pairs = append(pairs, pair)
}
```

### 6.7 CompletionDialog — 内联补全

唯一不由 `appModel` 管理的对话框，由 `chatPage` 直接控制：

```mermaid
graph LR
    ED["Editor textarea"] --> |输入 @| CD["CompletionDialog"]
    CD --> |CompletionProvider| CGI["Context Group (File/Folder)"]
    CD --> |CompletionSelectedMsg| ED
    ED --> |替换 @xxx 为值| ED
```

**伪文本输入框**：CompletionDialog 内部使用 `textarea.Model` 作为"伪"输入组件（`pseudoSearchTextArea`），实际编辑的仍是主编辑器。选中补全项后，用 `strings.Replace` 替换原文中的搜索字符串。

### 6.8 ThemeDialog — 主题切换

动态加载可用主题列表，选中后立即应用：

```go
case key.Matches(msg, themeKeys.Enter):
    if err := theme.SetTheme(selectedTheme); err != nil {
        return t, util.ReportError(err)
    }
    return t, util.CmdHandler(ThemeChangedMsg{ThemeName: selectedTheme})
```

`ThemeChangedMsg` 会传递给 `chatPage`，触发编辑器重新创建 textarea（因为主题色变了）。

### 6.9 InitDialog — 项目初始化

首次启动时弹出，解释 `OpenCode.md` 的作用（项目记忆文件）。

### 6.10 MultiArgumentsDialog — 多参数输入

用于命令模板中的 `$NAME` 参数收集。多个 `textinput.Model` 垂直排列，通过 Tab/Shift+Tab 在字段间切换：

```go
func (m MultiArgumentsDialogCmp) Update(msg tea.Msg) (tea.Model, tea.Cmd) {
    case key.Matches(msg, key.NewBinding(key.WithKeys("tab"))):
        m.inputs[m.focusIndex].Blur()
        m.focusIndex = (m.focusIndex + 1) % len(m.inputs)  // 循环
        m.inputs[m.focusIndex].Focus()
    case key.Matches(msg, key.NewBinding(key.WithKeys("enter"))):
        if m.focusIndex == len(m.inputs)-1 {
            // 最后一个字段，提交表单
            return m, util.CmdHandler(CloseMultiArgumentsDialogMsg{...})
        }
        m.inputs[m.focusIndex].Blur()
        m.focusIndex++
        m.inputs[m.focusIndex].Focus()
}
```

---

## 七、对话框与底层组件的交互

### 7.1 消息路由

```mermaid
sequenceDiagram
    participant TE as Terminal Event
    participant AM as appModel
    participant DLG as Active Dialog
    participant PG as Current Page
    participant CH as Child Components

    TE->>AM: tea.Msg
    AM->>AM: 检查是否有对话框打开
    alt 有对话框打开
        AM->>DLG: Update(msg)
        DLG-->>AM: (model, cmd)
        alt msg == KeyMsg
            AM->>AM: 拦截，不传递给 Page
        else msg != KeyMsg
            AM->>PG: Update(msg)
            PG->>CH: Update(msg)
        end
    else 无对话框
        AM->>PG: Update(msg)
        PG->>CH: Update(msg)
    end
```

### 7.2 消息广播

`tea.WindowSizeMsg` 和 `pubsub.Event` 等系统消息**始终广播**到所有组件：

```go
case tea.WindowSizeMsg:
    // 先更新所有对话框
    pr, permCmd := a.permissions.Update(msg)
    a.permissions = prm.(dialog.PermissionDialogCmp)
    // 再更新页面
    a.pages[a.currentPage], cmd = a.pages[a.currentPage].Update(msg)
```

这保证了对话框打开时，窗口 resize 不会导致布局错乱。

---

## 八、自适应尺寸策略

对话框尺寸策略汇总：

| 对话框 | 宽度 | 高度 | 策略 |
|--------|------|------|------|
| Quit | 内容自适应 | 内容自适应 | 最小化 |
| Help | 90 固定 | 窗口高度 | 最大可读 |
| Permission-Bash | 40% | 30% | 适中预览 |
| Permission-Edit | 80% | 80% | 大空间 Diff |
| Permission-Write | 80% | 80% | 大空间内容 |
| Permission-Fetch | 40% | 30% | 适中预览 |
| Session | max(30, min(calc, w-15)) | 10 行可见 | 弹性 |
| Command | 内容自适应 | 10 行可见 | 弹性 |
| Model | 40 固定 | 内容自适应 | 紧凑 |
| Theme | max(30, min(calc, w-15)) | 内容自适应 | 弹性 |
| FilePicker | 60 固定 | 20 固定 | 固定尺寸 |
| Init | 60 固定 | 内容自适应 | 适中 |
| MultiArgs | 60 固定 | 内容自适应 | 表单宽度 |

**精妙之处**：PermissionDialog 是唯一使用**百分比**的对话框，因为它需要显示代码/Diff，必须适配不同终端分辨率。其他对话框使用**内容自适应**或**固定像素**，因为它们的语义内容不依赖屏幕大小。

---

## 九、精妙设计分析

### 9.1 统一的模态遮罩系统

所有对话框通过同一套 `PlaceOverlay(col, row, overlay, appView, true)` 流程渲染，`shadow=true` 生成 `░░░` 遮罩。这意味着：
- 视觉一致性极强
- 新对话框只需实现 `View()` 即可获得一致的叠加效果
- 遮罩字符而非颜色模拟透明，兼容所有终端

### 9.2 隐式优先级栈

没有显式的对话框栈，而是通过 `if` 链顺序实现隐式优先级。`MultiArgumentsDialog` 优先级最高（因为它由命令触发，是嵌套最深层）。这种设计虽然不如显式栈灵活，但避免了复杂的栈管理代码。

### 9.3 消息拦截的"KeyMsg 独占"策略

对话框只拦截 `tea.KeyMsg`，不拦截其他消息类型。这保证了：
- 窗口 resize 时所有组件都能响应
- PubSub 事件（如 Agent 状态变化）能穿透对话框
- 定时器事件不被阻塞

### 9.4 自动 Help 集成

每个对话框通过 `BindingKeys()` 暴露按键绑定，Help 对话框打开时自动收集：

```go
bindings := layout.KeyMapToSlice(keys)
if p, ok := a.pages[a.currentPage].(layout.Bindings); ok {
    bindings = append(bindings, p.BindingKeys()...)
}
if a.showPermissions {
    bindings = append(bindings, a.permissions.BindingKeys()...)
}
a.help.SetBindings(bindings)
```

这意味着 Help 面板始终反映当前上下文的所有可用操作。

### 9.5 关闭消息模式

对话框不直接操作 `appModel` 的状态（如设置 `showQuit = false`），而是通过发送关闭消息让上层决定。这保持了组件的纯函数性质（Update 只返回新的 model 和 cmd），符合 Bubble Tea 的架构哲学。

### 9.6 PermissionDialog 的差异化内容渲染

PermissionDialog 是**唯一根据工具类型动态渲染不同内容**的对话框：
- Bash → 命令预览
- Edit → Diff 对比
- Write → 文件内容
- Fetch → URL 展示

这种差异化渲染让用户在授权前看到**足够但不过多**的信息，平衡了安全性和可用性。

### 9.7 文件浏览器的链式导航

FilePicker 使用 `DirNode` 双向链表 + `stack` 存储 cursor 位置，实现了完整的"前进/后退"浏览历史。每个层级记住 cursor 位置，返回时恢复，体验与 GUI 文件管理器一致。
