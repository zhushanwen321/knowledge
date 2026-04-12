# 12 - TUI 交互：对话框与编辑器

> 基于 OpenCode 源码深度分析
> 源文件: `internal/tui/components/dialog/*.go`, `internal/tui/components/chat/editor.go`, `internal/tui/tui.go`

---

## 一、对话框与编辑器的定位

OpenCode 的 TUI 交互层由两大子系统构成：

- **对话框系统**：模态覆盖层（Modal Overlay），处理用户确认、选择、配置等中断式交互
- **编辑器组件**：非模态的常驻输入区，负责消息文本输入和附件管理

两者通过 `chatPage` 协作：编辑器产生的 `SendMsg` 驱动对话流程，文件选择对话框产生的 `AttachmentAddedMsg` 为编辑器添加附件，权限对话框在工具调用时自动弹出阻断编辑。

```mermaid
graph TB
    subgraph "appModel (tui.go)"
        AM["appModel"]
        AM --> DLG["Dialog Overlay 层"]
        AM --> PG["Page 层 (chatPage)"]
    end

    DLG --> PD["PermissionDialog"]
    DLG --> SD["SessionDialog"]
    DLG --> MD["ModelDialog"]
    DLG --> FP["FilePickerDialog"]
    DLG --> QD["QuitDialog"]
    DLG --> HD["HelpDialog"]
    DLG --> TD["ThemeDialog"]
    DLG --> CMD["CommandDialog"]
    DLG --> ID["InitDialog"]
    DLG --> MAD["MultiArgumentsDialog"]

    PG --> ED["editorCmp"]
    PG --> CD["CompletionDialog (内联)"]

    FP --> |AttachmentAddedMsg| ED
    TD --> |ThemeChangedMsg| ED
    CD --> |CompletionSelectedMsg| ED
```

---

## 二、对话框系统架构

### 2.1 Overlay 模式

所有对话框由顶层 `appModel` 通过布尔标志管理显示状态，使用 `layout.PlaceOverlay` 实现居中渲染。每个对话框在 `appModel` 中对应一个 `showXxx` 布尔字段和一个组件实例：

```go
type appModel struct {
    showPermissions      bool
    permissions          dialog.PermissionDialogCmp
    showQuit             bool
    quit                 dialog.QuitDialog
    showSessionDialog    bool
    sessionDialog        dialog.SessionDialog
    // ...其他对话框同理
}
```

渲染时通过计算 `appView` 中心坐标放置对话框：

```go
if a.showQuit {
    overlay := a.quit.View()
    row := lipgloss.Height(appView)/2 - lipgloss.Height(overlay)/2
    col := lipgloss.Width(appView)/2 - lipgloss.Width(overlay)/2
    appView = layout.PlaceOverlay(col, row, overlay, appView, true)
}
```

`shadow=true` 参数生成 `░░░` 字符构成的半透明遮罩，模拟 GUI 的模态遮罩效果，且兼容所有终端（不依赖真透明度）。

### 2.2 消息拦截策略

对话框打开时，`appModel.Update` 对按键消息做独占拦截，非按键消息仍向下传递：

```go
if a.showQuit {
    q, quitCmd := a.quit.Update(msg)
    a.quit = q.(dialog.QuitDialog)
    cmds = append(cmds, quitCmd)
    if _, ok := msg.(tea.KeyMsg); ok {
        return a, tea.Batch(cmds...)  // 拦截按键
    }
}
```

这种"KeyMsg 独占"策略保证了：
- `tea.WindowSizeMsg` 始终广播到所有组件，对话框打开时窗口 resize 不导致布局错乱
- PubSub 事件（如 Agent 状态变化）能穿透对话框
- 定时器事件不被阻塞

### 2.3 互斥与优先级

对话框的拦截优先级由 `Update` 中的 `if` 链顺序决定。`MultiArgumentsDialog` 排在最前面，优先级最高。某些按键会主动关闭其他对话框，如 `ctrl+c` 会关闭除 `showQuit` 之外的所有对话框：

```go
case key.Matches(msg, keys.Quit):
    a.showQuit = !a.showQuit
    if a.showHelp { a.showHelp = false }
    if a.showSessionDialog { a.showSessionDialog = false }
    if a.showFilepicker { a.showFilepicker = false }
    // ...
```

### 2.4 关闭消息模式

对话框不直接操作 `appModel` 状态，而是通过发送关闭消息让上层处理。每个对话框定义独立的关闭消息类型：

```go
type CloseQuitMsg struct{}
type CloseSessionDialogMsg struct{}
type CloseModelDialogMsg struct{}
type CloseInitDialogMsg struct{ Initialize bool }
```

上层通过 `switch msg.(type)` 统一处理。这种模式保持了组件的纯函数性质，符合 Bubble Tea 的 Elm Architecture 哲学。

### 2.5 接口约定

所有对话框实现两个核心接口：

```go
type Bindings interface {
    BindingKeys() []key.Binding
}

type Model interface {
    Init() tea.Cmd
    Update(msg tea.Msg) (tea.Model, tea.Cmd)
    View() string
}
```

`BindingKeys()` 使对话框能自动将按键绑定注册到全局 Help 系统。Help 面板打开时，`appModel.View()` 收集当前上下文的所有绑定并展示：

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

---

## 三、对话框清单与分类

| # | 对话框 | 触发方式 | 导航模式 | 管理者 |
|---|--------|---------|---------|--------|
| 1 | QuitDialog | `ctrl+c` | 按钮切换 (Yes/No) | appModel |
| 2 | HelpDialog | `ctrl+h` / `ctrl+_` | 无导航，只读展示 | appModel |
| 3 | PermissionDialog | 自动弹出 (PubSub) | 按钮切换 (Allow/Session/Deny) | appModel |
| 4 | SessionDialog | `ctrl+s` | 列表导航 (上下) | appModel |
| 5 | CommandDialog | `ctrl+k` | 列表导航 (上下) | appModel |
| 6 | ModelDialog | `ctrl+o` | 二维导航 (上下+左右) | appModel |
| 7 | FilePickerDialog | `ctrl+f` | 二维导航 + 路径输入 | appModel |
| 8 | ThemeDialog | `ctrl+t` | 列表导航 (上下) | appModel |
| 9 | InitDialog | 首次启动 | 按钮切换 (Yes/No) | appModel |
| 10 | MultiArgumentsDialog | 命令触发 | 表单 Tab 切换 | appModel |
| 11 | CompletionDialog | `@` 键 | 列表导航 + 实时搜索 | chatPage |

从交互模式上可分为三类：

- **按钮型**（Quit/Permission/Init）：通过 `←/→/Tab` 切换选项
- **列表型**（Session/Command/Theme）：通过 `↑/↓/j/k` 选择项目
- **复合型**（Model/FilePicker）：二维导航 + 附加功能（Provider 切换 / 路径输入）

---

## 四、权限对话框 — 安全交互的核心

PermissionDialog 承载了 AI 工具权限控制的核心交互，是功能最复杂、尺寸策略最灵活的对话框。

### 4.1 三级权限响应

```go
const (
    PermissionAllow           PermissionAction = "allow"
    PermissionAllowForSession PermissionAction = "allow_session"
    PermissionDeny            PermissionAction = "deny"
)
```

- **Allow**：单次授权，仅当前工具调用
- **Allow for Session**：会话级持久授权，同类工具调用不再询问
- **Deny**：拒绝执行

### 4.2 差异化内容渲染

PermissionDialog 根据工具类型渲染不同的预览内容，让用户在授权前看到足够但不过多的信息：

```go
switch p.permission.ToolName {
case tools.BashToolName:
    contentFinal = p.renderBashContent()    // 命令预览
case tools.EditToolName:
    contentFinal = p.renderEditContent()    // Diff 对比
case tools.PatchToolName:
    contentFinal = p.renderPatchContent()   // Patch Diff
case tools.WriteToolName:
    contentFinal = p.renderWriteContent()   // 文件内容 Diff
case tools.FetchToolName:
    contentFinal = p.renderFetchContent()   // URL 展示
default:
    contentFinal = p.renderDefaultContent() // 描述文本
}
```

每种内容类型使用 viewport 组件实现滚动，内置两套缓存：

```go
diffCache     map[string]string  // Diff 渲染结果缓存
markdownCache map[string]string  // Markdown 渲染结果缓存
```

缓存按 Permission ID 索引，避免同一权限请求的重复计算。

### 4.3 自适应尺寸策略

PermissionDialog 是唯一使用百分比尺寸的对话框，因为代码/Diff 预览对屏幕空间敏感：

| 工具类型 | 宽度 | 高度 | 设计考量 |
|---------|------|------|---------|
| Bash | 40% | 30% | 命令通常较短，适中空间 |
| Edit/Patch | 80% | 80% | Diff 需要大空间对比 |
| Write | 80% | 80% | 文件内容需要大空间 |
| Fetch | 40% | 30% | URL 较短，适中空间 |
| Default | 70% | 50% | 描述文本，中等空间 |

### 4.4 按钮交互

三个按钮支持多种操作方式：
- `←/→/Tab`：循环切换选中按钮
- `a/s/d`：快捷键直接选择 Allow/Session/Deny
- `Enter/Space`：确认当前选中

按钮渲染通过 `selectedOption` 索引控制样式反转：选中按钮使用 `Primary` 色背景，未选中使用透明背景加 `Primary` 色文字。

---

## 五、模型选择对话框 — 双轴导航

ModelDialog 是唯一实现二维导航的对话框：纵轴为模型列表，横轴为 Provider 切换。

### 5.1 双轴结构

```text
┌─ Select OpenAI Model ────────┐
│ gpt-4o                        │  ← 纵轴：↑↓/jk
│ gpt-4o-mini                   │
│ o1                            │
│ o3                            │
│                               │
│                    ← ↑ →  ←─ │  ← 横轴指示器
└───────────────────────────────┘
         ↑
    ←→/hl 切换 Provider
```

Provider 按 `ProviderPopularity` 排序（OpenAI/Anthropic 等排在前面），模型按逆字母顺序排列（假设 LLM 命名一致则最新版排在前面）。

### 5.2 Provider 切换与模型记忆

```go
func (m *modelDialogCmp) switchProvider(offset int) {
    newOffset := m.hScrollOffset + offset
    if newOffset < 0 { newOffset = len(m.availableProviders) - 1 }  // 循环
    if newOffset >= len(m.availableProviders) { newOffset = 0 }
    m.provider = m.availableProviders[m.hScrollOffset]
    m.setupModelsForProvider(m.provider)
}
```

切换 Provider 时自动定位到当前正在使用的模型（如果属于该 Provider），通过 `selectedIdx` 和 `scrollOffset` 调整保持可见性。

### 5.3 滚动指示器

四维箭头动态显示当前位置的可滚动方向：

```go
func (m *modelDialogCmp) getScrollIndicators(maxWidth int) string {
    if m.scrollOffset > 0 { indicator += "↑ " }
    if m.scrollOffset+numVisibleModels < len(m.models) { indicator += "↓ " }
    if m.hScrollOffset > 0 { indicator = "← " + indicator }
    if m.hScrollOffset < len(m.availableProviders)-1 { indicator += "→" }
}
```

---

## 六、会话管理对话框

SessionDialog 提供会话列表浏览和切换功能，采用典型的列表导航模式。

### 6.1 虚拟滚动

当会话数量超过 `maxVisibleSessions`（10）时，采用中心对齐的虚拟滚动策略：

```go
if len(s.sessions) > maxVisibleSessions {
    halfVisible := maxVisibleSessions / 2
    if s.selectedIdx >= halfVisible && s.selectedIdx < len(s.sessions)-halfVisible {
        startIdx = s.selectedIdx - halfVisible  // 选中项居中
    } else if s.selectedIdx >= len(s.sessions)-halfVisible {
        startIdx = len(s.sessions) - maxVisibleSessions  // 尾部对齐
    }
}
```

### 6.2 弹性宽度

宽度计算使用 `max(30, min(calculated, width-15))` 三重约束：最小 30 字符保证可读性，最大不超过终端宽度减 15（留出边距），中间值由会话标题长度决定。

---

## 七、文件选择器 — 文件浏览器

FilePickerDialog 是最复杂的对话框之一，实现了完整的文件浏览、图片预览和附件上传功能。

### 7.1 双面板布局

```text
┌─────────────────────┐  ┌───────────────────┐
│ /Users/user/home     │  │                   │
│                      │  │   图片预览区域     │
│ ├── Documents/       │  │   (viewport)      │
│ ├── Downloads/       │  │                   │
│ ├── photo.jpg        │  │                   │
│ └── screenshot.png   │  │                   │
│                      │  │                   │
│ Press i to type path │  │                   │
└─────────────────────┘  └───────────────────┘
       文件列表面板             预览面板
```

左侧为文件列表，右侧为 viewport 预览面板，通过 `lipgloss.JoinHorizontal(lipgloss.Center, ...)` 并排渲染。

### 7.2 链式导航栈

使用双向链表 `DirNode` 记录目录层级，使用 `stack` 记录每层的 cursor 位置：

```go
type DirNode struct {
    parent    *DirNode
    child     *DirNode
    directory string
}
type stack []int  // 每层的 cursor 位置

func (s stack) Push(v int) stack { return append(s, v) }
func (s stack) Pop() (stack, int) {
    l := len(s)
    return s[:l-1], s[l-1]
}
```

进入子目录时 Push 当前 cursor 位置并创建子节点，返回上级时 Pop 恢复 cursor。用户浏览多层目录后返回时，cursor 精确恢复到之前的位置。

### 7.3 路径输入模式

按 `i` 键激活底部的 `textinput` 输入框，支持手动输入路径直接跳转。按 `Esc` 退出输入模式。

路径输入框和文件列表共享同一个按键空间，通过 `f.cwd.Focused()` 判断当前模式，避免按键冲突：

```go
if f.cwd.Focused() {
    f.cwd, cmd = f.cwd.Update(msg)  // 输入模式：按键给 textinput
}
switch {
case key.Matches(msg, filePickerKeyMap.Down):
    if !f.cwd.Focused() || msg.String() == downArrow {
        // 非输入模式：移动 cursor
    }
}
```

### 7.4 图片预览与附件验证

选中图片文件时异步生成预览：

```go
go func() {
    imageString, err := image.ImagePreview(f.viewport.Width-4, fullPath)
    f.viewport.SetContent(imageString)
}()
```

添加附件前执行多层校验：
1. 模型是否支持附件 (`SupportsAttachments`)
2. 文件扩展名是否支持 (`.jpg/.jpeg/.webp/.png`)
3. 文件大小是否超过 5MB 限制
4. MIME 类型自动检测 (`http.DetectContentType`)

文件过滤策略：只显示目录和图片文件，隐藏文件默认排除，目录优先于文件排序。`readDir` 还实现了 5 秒超时保护，避免网络挂载目录卡死 UI。

---

## 八、其他对话框

### 8.1 QuitDialog — 最简确认

默认选中 "No"（`selectedNo: true`），防止误操作退出。支持 `←/→/Tab` 切换、`y/n` 快捷键、`Enter/Space` 确认。

### 8.2 HelpDialog — 动态帮助

唯一不预定义内容的对话框。按键绑定由 `appModel.View()` 动态注入，包含全局绑定 + 当前页面绑定 + 当前对话框绑定。

去重算法反向遍历绑定列表，保留首次出现的按键：

```go
for i := len(bindings) - 1; i >= 0; i-- {
    k := strings.Join(b.Keys(), " ")
    if _, ok := seen[k]; ok { continue }
    seen[k] = struct{}{}
    result = append([]key.Binding{b}, result...)
}
```

多列布局：每列最多 10 行按键，超出自适应换列，按键列和描述列对齐。

### 8.3 CommandDialog — 命令选择器

基于 `SimpleList[Command]` 泛型列表构建。命令来源分为两类：

- **内置命令**：`init`（初始化项目）、`compact`（压缩会话）
- **自定义命令**：从 `$XDG_CONFIG_HOME/opencode/commands/`、`~/.opencode/commands/`、`$DATA_DIR/commands/` 加载 `.md` 文件

自定义命令支持 `$NAME` 形式的命名参数，匹配到参数后自动弹出 `MultiArgumentsDialog` 收集输入。

### 8.4 ThemeDialog — 主题切换

选中主题后立即调用 `theme.SetTheme()` 生效，同时发送 `ThemeChangedMsg` 通知 `chatPage` 重建编辑器的 textarea（因为主题色变了）。若选中当前已激活的主题，直接关闭不做重复切换。

### 8.5 InitDialog — 项目初始化

首次启动时通过 `config.ShouldShowInitDialog()` 判断是否显示。解释 `OpenCode.md` 的作用（项目记忆文件），用户可选择是否立即生成。

### 8.6 MultiArgumentsDialog — 多参数表单

用于命令模板的参数收集。多个 `textinput.Model` 垂直排列，通过 `Tab/Shift+Tab` 在字段间循环切换。最后一个字段按 `Enter` 提交表单。焦点字段使用 `Primary` 色高亮 label。

### 8.7 CompletionDialog — 内联补全

唯一不由 `appModel` 管理的对话框，由 `chatPage` 内部控制。使用 `pseudoSearchTextArea` 作为伪输入框捕获搜索文本，实际编辑仍发生在主编辑器。选中补全项后通过 `strings.Replace` 将 `@xxx` 替换为完整路径。

---

## 九、编辑器组件

编辑器 (`editorCmp`) 是 ChatPage 底部的常驻输入区域，职责单一：接收用户消息文本、管理附件、提供发送机制。

### 9.1 textarea 封装

选择 `bubbles/textarea` 而非 `bubbles/textinput`，因为需要多行输入支持。通过 `CreateTextArea` 工厂函数统一配置主题色：

```go
func CreateTextArea(existing *textarea.Model) textarea.Model {
    t := theme.CurrentTheme()
    ta := textarea.New()

    // Blurred 和 Focused 样式除光标外完全一致
    ta.BlurredStyle.Base = styles.BaseStyle().Background(bgColor).Foreground(textColor)
    ta.FocusedStyle.Base = styles.BaseStyle().Background(bgColor).Foreground(textColor)
    // ...

    ta.Prompt = " "           // 无视觉提示符
    ta.ShowLineNumbers = false
    ta.CharLimit = -1          // 无字符限制

    if existing != nil {
        ta.SetValue(existing.Value())
        ta.SetWidth(existing.Width())
        ta.SetHeight(existing.Height())
    }
    ta.Focus()
    return ta
}
```

Blurred 和 Focused 样式完全一致的设计决策意味着：焦点切换的视觉反馈仅通过光标位置变化体现，符合 TUI 输入框的惯例。用户通过光标而非颜色判断焦点。

`existing` 参数用于主题切换时重建 textarea 而不丢失用户输入——读取旧实例的值、宽度、高度来初始化新实例，体现"状态与表现分离"。

### 9.2 提示符设计

textarea 外部包裹 `>` 提示符，赋予 `Primary` 色加粗样式：

```go
style := lipgloss.NewStyle().Padding(0, 0, 0, 1).Bold(true).Foreground(t.Primary())
return lipgloss.JoinHorizontal(lipgloss.Top, style.Render(">"), m.textarea.View())
```

渲染效果：`> 用户在这里输入消息...`，模拟终端提示符的视觉感受。

### 9.3 发送与多行编辑

发送触发条件匹配 `enter` 和 `ctrl+s`，但引入了反斜杠续行机制：

```go
if m.textarea.Focused() && key.Matches(msg, editorMaps.Send) {
    value := m.textarea.Value()
    if len(value) > 0 && value[len(value)-1] == '\\' {
        // 末尾是 \ → 移除反斜杠并插入换行
        m.textarea.SetValue(value[:len(value)-1] + "\n")
        return m, nil
    } else {
        return m, m.send()
    }
}
```

选择 `\` 而非 `Shift+Enter` 作为换行方式的原因：
- 终端环境中 `Shift+Enter` 行为不一致（有的发送 `\r\n`，有的发送 `\n`）
- `\` 续行是 shell 用户熟悉的模式
- 实现更简单（检查最后一个字符），不依赖修饰符检测

### 9.4 外部编辑器集成

`Ctrl+E` 调用 `$EDITOR`（默认 `nvim`）打开临时文件编辑长消息：

```go
func (m *editorCmp) openEditor() tea.Cmd {
    editor := os.Getenv("EDITOR")
    if editor == "" { editor = "nvim" }
    tmpfile, _ := os.CreateTemp("", "msg_*.md")
    tmpfile.Close()
    c := exec.Command(editor, tmpfile.Name())
    c.Stdin = os.Stdin    // 编辑器直接与终端交互
    c.Stdout = os.Stdout
    c.Stderr = os.Stderr
    return tea.ExecProcess(c, func(err error) tea.Msg {
        content, _ := os.ReadFile(tmpfile.Name())
        if len(content) == 0 { return util.ReportWarn("Message is empty") }
        os.Remove(tmpfile.Name())
        return SendMsg{Text: string(content), Attachments: m.attachments}
    })
}
```

关键设计：
- `tea.ExecProcess` 自动处理 TUI 暂停/恢复、终端 raw mode 切换
- 临时文件后缀 `.md` 让编辑器自动启用 Markdown 语法高亮
- 空消息检查避免误发
- 已有附件随外部编辑器消息一起发送

### 9.5 附件管理

附件上限 5 个，在编辑器上方水平排列显示。文件名超过 10 字符截断为前 7 字符加 `...`。

删除模式通过 `Ctrl+R` 触发，进入后附件显示数字索引，按数字键直接删除对应附件。`Ctrl+R` 后再按 `r` 清空所有附件。`Esc` 退出删除模式。

这种"数字索引 + 一次按键"的删除方式比方向键选择快得多，适合附件数量少的场景，是 vim 风格"动词 + 名词"命令的微缩实现。

### 9.6 发送后自动清空

```go
func (m *editorCmp) send() tea.Cmd {
    if m.app.CoderAgent.IsSessionBusy(m.session.ID) {
        return util.ReportWarn("Agent is working, please wait...")
    }
    value := m.textarea.Value()
    m.textarea.Reset()          // 清空输入框
    attachments := m.attachments
    m.attachments = nil         // 清空附件
    // ...
}
```

同时清空输入框和附件列表，确保每条消息都是"干净"的。发送前检查 Agent 忙状态，防止对话状态混乱。`openEditor()` 也做了同样的忙状态检查。

### 9.7 补全集成

编辑器通过 `@` 键触发 CompletionDialog（由 chatPage 管理而非编辑器自身）。选中补全项后接收 `CompletionSelectedMsg`：

```go
case dialog.CompletionSelectedMsg:
    existingValue := m.textarea.Value()
    modifiedValue := strings.Replace(existingValue, msg.SearchString, msg.CompletionValue, 1)
    m.textarea.SetValue(modifiedValue)
```

例如输入 `@fil` 补全为 `@/path/to/file`，编辑器中的文本从 `Hello @fil` 变为 `Hello @/path/to/file`。

---

## 十、尺寸策略对比

| 对话框 | 宽度 | 高度 | 策略类型 |
|--------|------|------|---------|
| Quit | 内容自适应 | 内容自适应 | 最小化 |
| Help | 90 固定 | 窗口高度 | 最大可读 |
| Permission | 百分比 | 百分比 | 动态适配 |
| Session | 弹性 (max-min 约束) | 10 行可见 | 弹性 |
| Command | 内容自适应 | 10 行可见 | 弹性 |
| Model | 40 固定 | 内容自适应 | 紧凑 |
| Theme | 弹性 | 内容自适应 | 弹性 |
| FilePicker | 60/80 固定 | 20 固定 | 固定 |
| Init | 60 固定 | 内容自适应 | 适中 |
| MultiArgs | 60 固定 | 内容自适应 | 表单宽度 |
| 编辑器 | 容器宽度 | 容器高度 | 填充 |

PermissionDialog 使用百分比是因为代码/Diff 预览对分辨率敏感；FilePicker 使用固定值因为需要稳定的双面板比例；列表型对话框使用弹性策略以适配不同内容长度。

---

## 十一、按键导航体系统一性

所有对话框统一支持 hjkl + 方向键双套导航，但根据交互类型有不同的方向需求：

| 交互类型 | 对话框 | 上 | 下 | 左 | 右 | 确认 | 取消 |
|---------|--------|---|---|---|---|------|------|
| 按钮选择 | Quit/Init/Permission | - | - | ←/→/Tab | ←/→/Tab | Enter/Space | Esc |
| 单轴列表 | Session/Command/Theme | ↑/k | ↓/j | - | - | Enter | Esc |
| 双轴导航 | Model | ↑/k | ↓/j | ←/h | →/l | Enter | Esc |
| 文件浏览 | FilePicker | ↑/k | ↓/j | ←/h/Backspace | →/l | Enter | Esc |
| 表单输入 | MultiArgs | - | - | - | - | Enter/Tab | Esc |

快捷键设计遵循 vim 风格：`h` 向左（进入上级/前一个 Provider）、`l` 向右（进入子目录/下一个 Provider）、`j` 向下、`k` 向上。按钮型对话框额外支持 `y/n/a/s/d` 等单键快捷操作。

---

## 十二、设计精妙之处

### 12.1 统一的 Overlay 渲染管线

所有对话框通过同一套 `PlaceOverlay(col, row, overlay, appView, true)` 流程渲染。新增对话框只需实现 `View()` 方法，即可自动获得居中叠加 + 遮罩效果。这种设计降低了对话框组件的开发成本，且视觉一致性极强。

### 12.2 隐式优先级栈

没有显式的对话框栈数据结构，而是通过 `Update` 中的 `if` 链顺序实现隐式优先级。排在前面的对话框优先拦截按键。这种设计不如显式栈灵活（不支持对话框嵌套），但避免了复杂的栈管理代码，在 OpenCode 的使用场景中足够。

### 12.3 KeyMsg 独占与消息广播的分离

对话框只拦截 `tea.KeyMsg`，其他消息类型（`WindowSizeMsg`、`PubSub Event`）始终广播。这保证了：
- 窗口 resize 时所有组件（包括对话框本身）都能响应
- 后台事件（如 Agent 完成响应）不被对话框阻塞

### 12.4 编辑器的极简哲学

编辑器不是 IDE，只做必要的事：输入消息、管理附件、发送。所有高级编辑需求（语法高亮、多光标、代码补全）交给外部编辑器。这与 TUI 工具的哲学一致：做好一件事，复杂的交给专业工具。

### 12.5 反斜杠续行的兼容性考量

选择 `\` 而非 `Shift+Enter` 作为换行符，是因为终端环境中 `Shift+Enter` 的行为在不同终端模拟器之间不一致。`\` 续行是 shell 用户熟悉的模式，且实现简单（只检查最后一个字符），不依赖复杂的修饰符检测。

### 12.6 临时文件 + tea.ExecProcess 的外部编辑器集成

通过 `os.CreateTemp` 创建 `.md` 后缀临时文件，`tea.ExecProcess` 将终端控制权交给外部编辑器。`tea.ExecProcess` 自动处理 TUI 暂停/恢复、终端 raw mode 切换，用户在 vim 中看到的终端体验与独立运行 vim 完全一致——语法高亮、鼠标支持、分屏等全部可用。

### 12.7 PermissionDialog 的差异化渲染

根据工具类型动态调整对话框大小和内容预览：Bash 命令用紧凑空间显示，Edit Diff 用 80% 屏幕空间显示。这种差异化渲染让用户在授权前看到适当的信息量——既不会因信息过多而忽略关键内容，也不会因信息不足而盲目授权。

### 12.8 FilePicker 的链式导航记忆

使用 `DirNode` 双向链表 + `stack` 存储 cursor 位置，用户浏览多层目录后返回时 cursor 精确恢复。这种"记住浏览位置"的体验与 GUI 文件管理器一致，在 TUI 环境中属于较高的用户体验水准。

---

## 十三、设计局限

### 13.1 不支持对话框嵌套

当前架构中，同一时间只能有一个对话框完全拦截按键。虽然 `MultiArgumentsDialog` 可以在 `CommandDialog` 之后弹出（通过消息触发），但这是一个特例而非通用机制。如果未来需要对话框嵌套（如在 PermissionDialog 中弹出帮助），需要引入显式的对话框栈。

### 13.2 编辑器的 SetWidth 重复调用

```go
func (m *editorCmp) SetSize(width, height int) tea.Cmd {
    m.textarea.SetWidth(width - 3)  // 第一次：预留提示符
    m.textarea.SetHeight(height)
    m.textarea.SetWidth(width)      // 第二次：覆盖
    return nil
}
```

`SetWidth` 被调用了两次，第一次减 3 是为了预留提示符空间，但立即被第二次的 `width` 覆盖。这可能是遗留代码或对 textarea 内部宽度计算的 workaround。

### 13.3 FilePicker 预览的并发安全

图片预览使用 `go func()` 直接设置 `f.viewport.SetContent()`，没有加锁保护。在高频快速切换文件时可能出现竞态条件，虽然实际使用中因为图片加载较快而不太容易触发。

### 13.4 CompletionDialog 的伪输入框设计

CompletionDialog 使用 `pseudoSearchTextArea` 作为搜索输入框，但这与主编辑器 textarea 是两个独立实例。补全结果通过 `strings.Replace` 做文本替换，在 `@` 符号出现多次时可能替换错误的位置（虽然概率很低）。

### 13.5 SessionDialog 无搜索/筛选功能

会话列表只支持上下浏览，不支持搜索或筛选。当会话数量较多时，用户需要逐个浏览才能找到目标会话。
