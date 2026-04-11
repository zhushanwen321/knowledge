# 13 - TUI 交互：编辑器组件

> 基于 OpenCode 源码深度分析
> 源文件: `internal/tui/components/chat/editor.go`, `internal/tui/components/chat/chat.go`

---

## 一、编辑器定位与职责

在 OpenCode 的 TUI 架构中，编辑器 (`editorCmp`) 是一个**轻量级文本输入组件**，职责明确且单一：

1. 接收用户输入的对话消息
2. 管理消息附件
3. 提供发送机制（Enter 发送 / Ctrl+E 外部编辑器）
4. 支持简单的多行编辑

```mermaid
graph TB
    subgraph "Chat Page 底部"
        EC["editorCmp"]
        EC --> TA["textarea.Model (Bubble Tea)"]
        EC --> ATT["Attachments []message.Attachment"]
        EC --> DM["Delete Mode (ctrl+r)"]
    end

    TA --> |Enter| SEND["SendMsg"]
    TA --> |@| COMP["CompletionDialog"]
    TA --> |Ctrl+E| EDIT["External $EDITOR"]
    ATT --> |Ctrl+R+数字| DEL["Delete Attachment"]
```

它**不是**一个全功能代码编辑器，而是对话输入框。这与 Claude Code 等 AI 终端工具的设计理念一致：主编辑器在外部，TUI 只负责消息输入。

---

## 二、Bubble Tea textinput/textarea 的封装

### 2.1 使用 textarea 而非 textinput

OpenCode 选择了 `bubbles/textarea` 而非 `bubbles/textinput`，原因很明显：

| 特性 | textinput | textarea |
|------|-----------|----------|
| 多行 | 不支持 | 原生支持 |
| 滚动 | 水平滚动 | 垂直滚动 |
| 高度 | 固定 1 行 | 可配置 |
| 适用场景 | 单行输入 | 多行消息 |

### 2.2 主题适配的 CreateTextArea 函数

每次创建/重建编辑器时，通过 `CreateTextArea` 函数统一配置主题色：

```go
func CreateTextArea(existing *textarea.Model) textarea.Model {
    t := theme.CurrentTheme()
    ta := textarea.New()

    // Blurred 状态（非焦点）
    ta.BlurredStyle.Base = styles.BaseStyle().Background(bgColor).Foreground(textColor)
    ta.BlurredStyle.CursorLine = styles.BaseStyle().Background(bgColor)
    ta.BlurredStyle.Placeholder = styles.BaseStyle().Background(bgColor).Foreground(textMutedColor)
    ta.BlurredStyle.Text = styles.BaseStyle().Background(bgColor).Foreground(textColor)

    // Focused 状态（焦点）
    ta.FocusedStyle.Base = styles.BaseStyle().Background(bgColor).Foreground(textColor)
    ta.FocusedStyle.CursorLine = styles.BaseStyle().Background(bgColor)
    ta.FocusedStyle.Placeholder = styles.BaseStyle().Background(bgColor).Foreground(textMutedColor)
    ta.FocusedStyle.Text = styles.BaseStyle().Background(bgColor).Foreground(textColor)

    // 关键配置
    ta.Prompt = " "           // 自定义提示符
    ta.ShowLineNumbers = false // 不需要行号
    ta.CharLimit = -1          // 无字符限制

    // 恢复已有内容
    if existing != nil {
        ta.SetValue(existing.Value())
        ta.SetWidth(existing.Width())
        ta.SetHeight(existing.Height())
    }

    ta.Focus() // 自动获取焦点
    return ta
}
```

**精妙之处**：Blurred 和 Focused 样式完全一致（除了光标），这意味着焦点切换的视觉反馈非常微妙——仅光标位置变化。这符合 TUI 输入框的惯例：用户通过光标而非颜色判断焦点。

### 2.3 提示符设计

```go
// editor.go
ta.Prompt = " "  // 空格作为提示符

// View 方法中
style := lipgloss.NewStyle().Padding(0, 0, 0, 1).Bold(true).Foreground(t.Primary())
return lipgloss.JoinHorizontal(lipgloss.Top, style.Render(">"), m.textarea.View())
```

编辑器在 textarea 外部包裹了 `>` 提示符，并赋予 Primary 色加粗样式：

```
> 用户在这里输入消息...
```

这模拟了终端提示符的视觉效果，给用户一种"在 shell 中输入"的直觉。

---

## 三、外部编辑器集成（Ctrl+E 打开 $EDITOR）

这是编辑器组件**最强大的功能**。当用户需要输入长消息时，可以调用外部编辑器（如 vim、nvim、emacs）：

```mermaid
sequenceDiagram
    participant USR as 用户
    participant ED as editorCmp
    participant FS as 文件系统
    participant EXT as $EDITOR (vim/nvim)
    participant CP as ChatPage

    USR->>ED: Ctrl+E
    ED->>FS: 创建临时文件 (msg_*.md)
    ED->>EXT: 启动编辑器 (tmpfile)
    EXT->>USR: 用户编辑
    USR->>EXT: 保存并退出
    EXT-->>ED: 进程退出回调
    ED->>FS: 读取临时文件内容
    ED->>FS: 删除临时文件
    ED->>CP: SendMsg{Text: 内容, Attachments: 已有附件}
```

### 3.1 实现细节

```go
func (m *editorCmp) openEditor() tea.Cmd {
    editor := os.Getenv("EDITOR")
    if editor == "" {
        editor = "nvim"  // 默认 nvim
    }

    tmpfile, err := os.CreateTemp("", "msg_*.md")
    if err != nil {
        return util.ReportError(err)
    }
    tmpfile.Close()

    c := exec.Command(editor, tmpfile.Name())
    c.Stdin = os.Stdin
    c.Stdout = os.Stdout
    c.Stderr = os.Stderr

    return tea.ExecProcess(c, func(err error) tea.Msg {
        if err != nil {
            return util.ReportError(err)
        }
        content, err := os.ReadFile(tmpfile.Name())
        if err != nil {
            return util.ReportError(err)
        }
        if len(content) == 0 {
            return util.ReportWarn("Message is empty")
        }
        os.Remove(tmpfile.Name())  // 清理临时文件
        attachments := m.attachments
        m.attachments = nil
        return SendMsg{
            Text:        string(content),
            Attachments: attachments,
        }
    })
}
```

**关键设计决策**：

1. **`tea.ExecProcess`**：使用 Bubble Tea 的进程执行 API，自动暂停 TUI 渲染、传递终端控制权给子进程、进程结束后恢复 TUI
2. **临时文件**：`msg_*.md` 后缀，编辑器自动启用 Markdown 语法高亮
3. **附件保留**：用外部编辑器时，已有的附件会保留并随消息发送
4. **空消息检查**：退出编辑器后检查内容是否为空，避免误发空消息
5. **`Stdin/Stdout/Stderr` 直接传递**：编辑器直接与终端交互，而非通过管道

---

## 四、发送机制与快捷键

### 4.1 发送触发

```go
// 匹配 Enter 或 Ctrl+S
if m.textarea.Focused() && key.Matches(msg, editorMaps.Send) {
    value := m.textarea.Value()
    if len(value) > 0 && value[len(value)-1] == '\\' {
        // 末尾是 \ → 插入换行
        m.textarea.SetValue(value[:len(value)-1] + "\n")
        return m, nil
    } else {
        // 否则发送消息
        return m, m.send()
    }
}
```

**精妙的多行支持**：通过末尾反斜杠 `\` 实现换行，类似 shell 的续行符：

```
> 这是一个很长的消息，\
  我需要换行继续写... [Enter]
> （消息未发送，光标在第二行）
> 这是第二行。\
  还有第三行 [Enter]
> （仍然未发送）
> 现在发送 [Enter]
> （消息发送！）
```

这与传统的 Shift+Enter 换行不同，反斜杠方案：
- 在纯终端环境中更自然（shell 用户习惯）
- 避免了 Shift+Enter 在某些终端模拟器的兼容问题
- 提供明确的"续行"意图标识

### 4.2 发送逻辑

```go
func (m *editorCmp) send() tea.Cmd {
    if m.app.CoderAgent.IsSessionBusy(m.session.ID) {
        return util.ReportWarn("Agent is working, please wait...")
    }

    value := m.textarea.Value()
    m.textarea.Reset()          // 清空输入框
    attachments := m.attachments
    m.attachments = nil         // 发送后清空附件

    if value == "" {
        return nil              // 空消息不发
    }
    return tea.Batch(
        util.CmdHandler(SendMsg{
            Text:        value,
            Attachments: attachments,
        }),
    )
}
```

发送后自动清空输入框和附件列表，为用户准备好输入下一条消息。

---

## 五、附件管理

### 5.1 附件显示

附件在输入框上方水平排列，每个附件显示文件名（超过 10 字符截断）：

```
📄 photo.jpg  📄 screenshot.pn...
> 输入消息...
```

```go
func (m *editorCmp) attachmentsContent() string {
    for i, attachment := range m.attachments {
        var filename string
        if len(attachment.FileName) > 10 {
            filename = fmt.Sprintf(" %s %s...", styles.DocumentIcon, attachment.FileName[0:7])
        } else {
            filename = fmt.Sprintf(" %s %s", styles.DocumentIcon, attachment.FileName)
        }
        if m.deleteMode {
            filename = fmt.Sprintf("%d%s", i, filename)  // 删除模式显示索引
        }
        styledAttachments = append(styledAttachments, attachmentStyles.Render(filename))
    }
    return lipgloss.JoinHorizontal(lipgloss.Left, styledAttachments...)
}
```

### 5.2 删除模式

通过 `Ctrl+R` 进入删除模式，附件显示索引号，按数字键删除：

```go
if key.Matches(msg, DeleteKeyMaps.AttachmentDeleteMode) {
    m.deleteMode = true
    return m, nil
}

// 数字键删除
if m.deleteMode && len(msg.Runes) > 0 && unicode.IsDigit(msg.Runes[0]) {
    num := int(msg.Runes[0] - '0')
    m.deleteMode = false
    if num < 10 && len(m.attachments) > num {
        if num == 0 {
            m.attachments = m.attachments[num+1:]  // 删除第一个
        } else {
            m.attachments = slices.Delete(m.attachments, num, num+1)
        }
        return m, nil
    }
}
```

**索引 0 的特殊处理**：`num == 0` 时删除索引 0 的元素（`m.attachments[1:]`），而非 `slices.Delete(m.attachments, 0, 1)`。这是因为数字 `0` 在键盘上是有效的数字键。

**全部删除**：`Ctrl+R` 后再按 `r` 清空所有附件：

```go
if key.Matches(msg, DeleteKeyMaps.DeleteAllAttachments) && m.deleteMode {
    m.deleteMode = false
    m.attachments = nil
    return m, nil
}
```

### 5.3 附件来源

附件通过 `FilePickerDialog` 添加，选中图片后发送 `dialog.AttachmentAddedMsg`：

```go
case dialog.AttachmentAddedMsg:
    if len(m.attachments) >= maxAttachments {
        logging.ErrorPersist(fmt.Sprintf("cannot add more than %d images", maxAttachments))
        return m, cmd
    }
    m.attachments = append(m.attachments, msg.Attachment)
```

---

## 六、多行编辑

编辑器的多行编辑有两种方式：

### 6.1 反斜杠续行（主要方式）

在行末输入 `\` 然后按 Enter，插入换行符而非发送：

```go
if len(value) > 0 && value[len(value)-1] == '\\' {
    m.textarea.SetValue(value[:len(value)-1] + "\n")
    return m, nil  // 吞掉 Enter，不发送
}
```

### 6.2 textarea 原生多行

`bubbles/textarea` 本身支持多行编辑（通过 `ta.CharLimit = -1` 不设字符限制），用户可以直接在 textarea 中按 Enter 换行——但 OpenCode 拦截了 Enter 键作为发送，所以只能用 `\` 方式换行。

**设计权衡**：
- **优点**：Enter 一键发送，速度快，符合聊天场景
- **缺点**：不如 Shift+Enter 直观
- **补偿**：Ctrl+E 外部编辑器弥补了长文本编辑需求

---

## 七、补全集成

编辑器通过 `@` 键触发补全对话框（由 `chatPage` 管理，非编辑器自身）：

```go
// page/chat.go
case key.Matches(msg, keyMap.ShowCompletionDialog):
    p.showCompletionDialog = true
    // 继续传递按键给 layout -> chat
```

补全对话框打开后，编辑器继续接收按键（用于输入搜索文本），选中补全项后替换原文：

```go
// editor.go — 接收补全结果
case dialog.CompletionSelectedMsg:
    existingValue := m.textarea.Value()
    modifiedValue := strings.Replace(existingValue, msg.SearchString, msg.CompletionValue, 1)
    m.textarea.SetValue(modifiedValue)
    return m, nil
```

例如输入 `@fil` 补全为 `@/path/to/file` 后，编辑器中的文本从 `Hello @fil` 变为 `Hello @/path/to/file`。

---

## 八、主题切换适配

当主题切换时，编辑器需要重建以应用新的主题色：

```go
// editor.go
case dialog.ThemeChangedMsg:
    m.textarea = CreateTextArea(&m.textarea)  // 重建 textarea，保留已有内容
```

`CreateTextArea` 接受已有 `textarea.Model` 的引用，读取其 `Value()`、`Width()`、`Height()` 后创建新实例，确保主题切换不丢失用户输入。

---

## 九、按键绑定汇总

```go
var editorMaps = EditorKeyMaps{
    Send:       key.NewBinding(key.WithKeys("enter", "ctrl+s"), key.WithHelp("enter", "send message")),
    OpenEditor: key.NewBinding(key.WithKeys("ctrl+e"), key.WithHelp("ctrl+e", "open editor")),
}

var DeleteKeyMaps = DeleteAttachmentKeyMaps{
    AttachmentDeleteMode:   key.NewBinding(key.WithKeys("ctrl+r"), key.WithHelp("ctrl+r+{i}", "delete attachment")),
    Escape:                 key.NewBinding(key.WithKeys("esc"), key.WithHelp("esc", "cancel delete mode")),
    DeleteAllAttachments:   key.NewBinding(key.WithKeys("r"), key.WithHelp("ctrl+r+r", "delete all attachments")),
}
```

完整快捷键表：

| 快捷键 | 功能 |
|--------|------|
| `Enter` | 发送消息（行末 `\` 则换行） |
| `Ctrl+S` | 发送消息 |
| `Ctrl+E` | 打开外部编辑器 |
| `@` | 触发自动补全 |
| `Ctrl+R` | 进入附件删除模式 |
| `0-9` | 删除模式下按数字删除对应附件 |
| `r` | 删除模式下删除所有附件 |
| `Esc` | 退出删除模式 |

---

## 十、编辑器与消息系统的绑定

编辑器是消息流的**生产者**：

```mermaid
sequenceDiagram
    participant ED as editorCmp
    participant CP as ChatPage
    participant CA as CoderAgent
    participant MS as MessageService

    ED->>CP: SendMsg{Text, Attachments}
    CP->>CP: session.ID == "" ? 创建 Session
    CP->>CA: agent.Run(sessionID, text, attachments...)
    CA->>MS: 创建 User Message
    CA-->>ED: 通过 PubSub 触发 messagesCmp 更新
```

编辑器的状态与 Session 绑定：

```go
case SessionSelectedMsg:
    if msg.ID != m.session.ID {
        m.session = msg
    }
    return m, nil
```

Session 切换时，编辑器保持独立（不清空），因为用户可能切换到另一个 Session 但仍想保留输入框内容。

---

## 十一、尺寸自适应

编辑器通过 `SetSize` 方法适配容器：

```go
func (m *editorCmp) SetSize(width, height int) tea.Cmd {
    m.width = width
    m.height = height
    m.textarea.SetWidth(width - 3)  // 减去提示符和 padding
    m.textarea.SetHeight(height)
    m.textarea.SetWidth(width)      // 重新设置（可能覆盖了上面的设置）
    return nil
}
```

注意 `SetWidth` 被调用了两次。第一次减 3 是为了预留提示符空间，第二次是最终宽度。这是 textarea 内部宽度计算的一个 workaround。

---

## 十二、精妙设计分析

### 12.1 极简编辑器哲学

编辑器不是 IDE，它只做必要的事：输入消息、管理附件、发送。所有高级编辑需求（代码编辑、语法高亮、多光标）交给外部编辑器。这与 TUI 工具的一贯哲学一致：做好一件事，复杂的交给专业工具。

### 12.2 反斜杠续行 vs Shift+Enter

选择 `\` 而非 `Shift+Enter` 作为换行符是一个有意为之的设计决策：
- 终端环境中 `Shift+Enter` 的行为不一致（有些模拟器发送 `\r\n`，有些发送 `\n`）
- `\` 续行是 shell 用户熟悉的模式
- 实现更简单（检查最后一个字符），不依赖复杂的按键修饰符检测

### 12.3 临时文件 + tea.ExecProcess 的外部编辑器集成

这是最精巧的设计之一。通过 `os.CreateTemp` 创建临时文件，`tea.ExecProcess` 将终端控制权交给外部编辑器：

```go
c := exec.Command(editor, tmpfile.Name())
c.Stdin = os.Stdin   // 编辑器直接读取终端
c.Stdout = os.Stdout // 编辑器直接写入终端
c.Stderr = os.Stderr
return tea.ExecProcess(c, func(err error) tea.Msg {
    // 回调在进程结束后执行
})
```

`tea.ExecProcess` 自动处理：
1. 暂停 TUI 渲染循环
2. 切换到原始终端模式（raw mode 退出）
3. 运行子进程
4. 子进程结束后恢复 TUI 渲染

这意味着用户在 vim 中看到的终端体验与独立运行 vim 完全一致——语法高亮、鼠标支持、分屏等全部可用。

### 12.4 删除模式的数字索引设计

附件删除不使用方向键选择，而是用 `Ctrl+R + 数字` 直接定位。对于最多 5 个附件，这比方向键选择快得多：
- 1 次按键组合进入模式
- 1 次按键删除目标

这是 vim 风格"动词 + 名词"命令的微缩实现。

### 12.5 发送后自动清空

编辑器的 `send()` 方法同时清空输入框和附件列表。这确保了每条消息都是"干净"的，不会意外将上次输入的内容发送给新的对话。附件也同理——已发送的附件不会保留在输入框中。

### 12.6 主题切换的无感重建

`CreateTextArea(&m.textarea)` 在主题切换时重建编辑器，但通过读取 `existing` 的值、宽度、高度来初始化新实例。用户的输入不会丢失，但视觉样式立即更新。这是"状态与表现分离"思想的体现：textarea 的值是状态，样式是表现。

### 12.7 忙状态拦截

编辑器在发送前检查 Agent 是否忙碌：

```go
if m.app.CoderAgent.IsSessionBusy(m.session.ID) {
    return util.ReportWarn("Agent is working, please wait...")
}
```

同时 `openEditor()` 也做了同样检查。这防止了用户在 Agent 生成响应时意外发送新消息导致对话状态混乱。
