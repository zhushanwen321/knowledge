# OpenCode TUI 交互 - 主题与样式深度分析

## 主题系统架构

OpenCode 的主题系统位于 `internal/tui/theme/` 目录，采用 **接口 + 注册表 + 全局管理器** 的三层架构：

```
Theme 接口
  │
  ├── BaseTheme 基础实现（所有颜色的字段存储）
  │     ├── OpenCodeTheme     品牌主题
  │     ├── CatppuccinTheme   流行社区主题
  │     ├── DraculaTheme      经典暗色主题
  │     ├── GruvboxTheme      复古风格主题
  │     ├── MonokaiTheme      编辑器经典主题
  │     ├── OneDarkTheme      Atom 风格
  │     ├── TokyonightTheme   夜间主题
  │     ├── FlexokiTheme      柔化主题
  │     └── TronTheme         Tron 科幻风
  │
  └── Manager（全局管理器）
        ├── RegisterTheme()   注册主题
        ├── SetTheme()        切换主题
        ├── CurrentTheme()    获取当前主题
        └── AvailableThemes() 列出可用主题
```

核心源文件：
- `/Users/zhushanwen/GitApp/opencode-ai/internal/tui/theme/theme.go` —— 接口定义
- `/Users/zhushanwen/GitApp/opencode-ai/internal/tui/theme/manager.go` —— 主题管理器
- `/Users/zhushanwen/GitApp/opencode-ai/internal/tui/styles/styles.go` —— 样式工厂函数

## Theme 接口设计

`/Users/zhushanwen/GitApp/opencode-ai/internal/tui/theme/theme.go`

Theme 接口定义了 **57 个方法**，覆盖了终端 UI 所需的所有颜色语义：

```go
type Theme interface {
    // 基础色（3个）
    Primary() lipgloss.AdaptiveColor
    Secondary() lipgloss.AdaptiveColor
    Accent() lipgloss.AdaptiveColor
    
    // 状态色（4个）
    Error() lipgloss.AdaptiveColor
    Warning() lipgloss.AdaptiveColor
    Success() lipgloss.AdaptiveColor
    Info() lipgloss.AdaptiveColor
    
    // 文本色（3个）
    Text() lipgloss.AdaptiveColor
    TextMuted() lipgloss.AdaptiveColor
    TextEmphasized() lipgloss.AdaptiveColor
    
    // 背景色（3个）
    Background() lipgloss.AdaptiveColor
    BackgroundSecondary() lipgloss.AdaptiveColor
    BackgroundDarker() lipgloss.AdaptiveColor
    
    // 边框色（3个）
    BorderNormal() lipgloss.AdaptiveColor
    BorderFocused() lipgloss.AdaptiveColor
    BorderDim() lipgloss.AdaptiveColor
    
    // Diff 视图（13个）
    DiffAdded() lipgloss.AdaptiveColor
    DiffRemoved() lipgloss.AdaptiveColor
    // ...
    
    // Markdown 渲染（14个）
    MarkdownText() lipgloss.AdaptiveColor
    MarkdownHeading() lipgloss.AdaptiveColor
    // ...
    
    // 语法高亮（9个）
    SyntaxComment() lipgloss.AdaptiveColor
    SyntaxKeyword() lipgloss.AdaptiveColor
    // ...
}
```

### 为什么使用 lipgloss.AdaptiveColor？

所有颜色都返回 `lipgloss.AdaptiveColor` 而非简单的 hex 字符串：

```go
type AdaptiveColor struct {
    Light string  // 浅色终端背景下的颜色
    Dark  string  // 深色终端背景下的颜色
}
```

这使得**每个主题都能同时支持明暗两种终端环境**，lipgloss 会在运行时通过 `lipgloss.HasDarkBackground()` 自动检测并选择对应值。

## BaseTheme 的嵌入模式

`BaseTheme` 使用了 Go 中经典的**嵌入组合**模式来减少重复代码：

```go
type BaseTheme struct {
    PrimaryColor       lipgloss.AdaptiveColor
    SecondaryColor     lipgloss.AdaptiveColor
    // ... 57 个颜色字段
}

// 实现 Theme 接口的所有方法
func (t *BaseTheme) Primary() lipgloss.AdaptiveColor { return t.PrimaryColor }
func (t *BaseTheme) Secondary() lipgloss.AdaptiveColor { return t.SecondaryColor }
// ... 55 个更多方法
```

具体主题只需嵌入 `BaseTheme` 并填充字段：

```go
type OpenCodeTheme struct {
    BaseTheme  // 嵌入，自动实现 Theme 接口
}

func NewOpenCodeTheme() *OpenCodeTheme {
    theme := &OpenCodeTheme{}
    theme.PrimaryColor = lipgloss.AdaptiveColor{Dark: "#fab283", Light: "#3b7dd8"}
    // ... 填充所有字段
    return theme
}
```

**设计评价**：这种模式避免了为每个主题重复写 57 个方法，但同时保持了接口层面的灵活性——如果某个主题需要动态计算颜色（而非静态值），可以随时覆写对应方法。

## 主题注册与切换

`/Users/zhushanwen/GitApp/opencode-ai/internal/tui/theme/manager.go`

### 全局管理器模式

```go
type Manager struct {
    themes      map[string]Theme
    currentName string
    mu          sync.RWMutex   // 读写锁保证线程安全
}

var globalManager = &Manager{
    themes:      make(map[string]Theme),
    currentName: "",
}
```

### 主题的 `init()` 自注册

每个主题文件都在 `init()` 函数中自动注册：

```go
// catppuccin.go
func init() {
    RegisterTheme("catppuccin", NewCatppuccinTheme())
}

// dracula.go
func init() {
    RegisterTheme("dracula", NewDraculaTheme())
}
```

这带来了**零配置发现**——编译时所有主题自动注册，运行时只需调用 `AvailableThemes()` 即可获取列表。

### 主题切换的完整链路

```mermaid
sequenceDiagram
    participant User
    participant ThemeDialog
    participant Manager
    participant Config
    participant Components
    participant UI

    User->>ThemeDialog: 选择 "catppuccin"
    ThemeDialog->>Manager: SetTheme("catppuccin")
    Manager->>Manager: 更新 currentName
    Manager->>Config: updateConfigTheme("catppuccin")
    Config->>Config: 写入 .opencode.json
    Manager-->>ThemeDialog: nil (成功)
    ThemeDialog->>Components: ThemeChangedMsg{ThemeName: "catppuccin"}
    
    par 广播到所有组件
        Components->>UI: 重新渲染（使用新主题颜色）
        Components->>Components: 更新内部样式
    end
```

`SetTheme` 方法做了两件事：

```go
func SetTheme(name string) error {
    globalManager.mu.Lock()
    defer globalManager.mu.Unlock()
    
    delete(styles.Registry, "charm")  // 清除 Chroma 默认样式
    
    if _, exists := globalManager.themes[name]; !exists {
        return fmt.Errorf("theme '%s' not found", name)
    }
    
    globalManager.currentName = name
    
    // 持久化到配置文件
    if err := updateConfigTheme(name); err != nil {
        logging.Warn("Warning: Failed to update config file with new theme", "err", err)
    }
    return nil
}
```

**注意**：`delete(styles.Registry, "charm")` 这行清除了 Chroma 语法高亮库的默认注册样式，确保后续语法高亮完全使用自定义主题颜色。

### 主题排序

```go
func AvailableThemes() []string {
    names := make([]string, 0, len(globalManager.themes))
    for name := range globalManager.themes {
        names = append(names, name)
    }
    slices.SortFunc(names, func(a, b string) int {
        if a == "opencode" { return -1 }      // 品牌主题排第一
        if b == "opencode" { return 1 }
        return strings.Compare(a, b)           // 其余按字母排序
    })
    return names
}
```

默认排序确保 "opencode" 始终在列表顶部，体现品牌优先级。

## Catppuccin 主题集成

`/Users/zhushanwen/GitApp/opencode-ai/internal/tui/theme/catppuccin.go`

Catppuccin 是一个流行的社区配色方案。OpenCode 通过官方 Go 库集成：

```go
import catppuccin "github.com/catppuccin/go"

func NewCatppuccinTheme() *CatppuccinTheme {
    mocha := catppuccin.Mocha   // 暗色变体
    latte := catppuccin.Latte   // 亮色变体
    
    theme := &CatppuccinTheme{}
    theme.PrimaryColor = lipgloss.AdaptiveColor{
        Dark:  mocha.Blue().Hex,   // #89b4fa
        Light: latte.Blue().Hex,   // #1e66f5
    }
    theme.SecondaryColor = lipgloss.AdaptiveColor{
        Dark:  mocha.Mauve().Hex,  // #cba6f7
        Light: latte.Mauve().Hex,  // #8839ef
    }
    // ...
}
```

**关键洞察**：Catppuccin 主题的暗色背景使用了硬编码值 `#212121`（而非 Mocha 的默认 `#1e1e2e`），这是为了与 OpenCode 的整体视觉风格保持一致：

```go
theme.BackgroundColor = lipgloss.AdaptiveColor{
    Dark:  "#212121",  // OpenCode 标准背景，非 Mocha 原生值
    Light: "#EEEEEE",
}
```

这反映了一个设计取舍——**社区主题需要适配产品的品牌视觉规范**，而非完全照搬。

## 样式复用策略

`/Users/zhushanwen/GitApp/opencode-ai/internal/tui/styles/` 目录提供了样式工厂函数层。

### 工厂函数模式

```go
// 获取当前主题并应用
func BaseStyle() lipgloss.Style {
    t := theme.CurrentTheme()
    return lipgloss.NewStyle().
        Background(t.Background()).
        Foreground(t.Text())
}

func Bold() lipgloss.Style    { return Regular().Bold(true) }
func Padded() lipgloss.Style  { return Regular().Padding(0, 1) }

func Border() lipgloss.Style {
    t := theme.CurrentTheme()
    return Regular().
        Border(lipgloss.NormalBorder()).
        BorderForeground(t.BorderNormal())
}

func FocusedBorder() lipgloss.Style {
    t := theme.CurrentTheme()
    return Regular().
        Border(lipgloss.NormalBorder()).
        BorderForeground(t.BorderFocused())
}
```

### 颜色快捷访问

```go
func PrimaryColor() lipgloss.AdaptiveColor   { return theme.CurrentTheme().Primary() }
func ErrorColor() lipgloss.AdaptiveColor     { return theme.CurrentTheme().Error() }
func TextMutedColor() lipgloss.AdaptiveColor { return theme.CurrentTheme().TextMuted() }
// ... 更多快捷函数
```

### 使用模式

在组件中，样式调用形成链式表达：

```go
// 权限对话框按钮样式
allowStyle := styles.BaseStyle()
allowStyle = allowStyle.
    Background(t.Primary()).
    Foreground(t.Background()).
    Padding(0, 1)

allowButton := allowStyle.Render("Allow (a)")
```

**设计评价**：工厂函数消除了重复代码——每个组件不需要手动调用 `theme.CurrentTheme()` 和设置背景/前景色。但这也意味着每次调用都会重新查询全局管理器，在高性能场景下可能有微小开销（实践中影响可忽略）。

## Markdown 渲染与主题集成

`/Users/zhushanwen/GitApp/opencode-ai/internal/tui/styles/markdown.go`

这是主题系统最复杂的应用场景——将 57 个主题颜色映射到 Glamour（终端 Markdown 渲染器）的 `ansi.StyleConfig` 结构。

### 样式映射

```go
func generateMarkdownStyleConfig() ansi.StyleConfig {
    t := theme.CurrentTheme()
    
    return ansi.StyleConfig{
        Document: ansi.StyleBlock{
            StylePrimitive: ansi.StylePrimitive{
                Color: stringPtr(adaptiveColorToString(t.MarkdownText())),
            },
        },
        Heading: ansi.StyleBlock{
            StylePrimitive: ansi.StylePrimitive{
                Color: stringPtr(adaptiveColorToString(t.MarkdownHeading())),
                Bold:  boolPtr(true),
            },
        },
        CodeBlock: ansi.StyleCodeBlock{
            Chroma: &ansi.Chroma{
                Comment: ansi.StylePrimitive{
                    Color: stringPtr(adaptiveColorToString(t.SyntaxComment())),
                },
                Keyword: ansi.StylePrimitive{
                    Color: stringPtr(adaptiveColorToString(t.SyntaxKeyword())),
                },
                // ... 20+ 种语法 token 类型
            },
        },
        // ...
    }
}
```

### 自适应颜色转换

Glamour 使用字符串颜色值，而主题是 `AdaptiveColor`，需要转换：

```go
func adaptiveColorToString(color lipgloss.AdaptiveColor) string {
    if lipgloss.HasDarkBackground() {
        return color.Dark
    }
    return color.Light
}
```

这是主题系统的**核心桥接函数**——在渲染时根据终端背景选择正确的颜色值。

### 背景色强制替换

Chroma 语法高亮有时会输出自己的 ANSI 背景色序列。`ForceReplaceBackgroundWithLipgloss` 函数通过正则替换确保背景色与主题一致：

```go
func ForceReplaceBackgroundWithLipgloss(input string, newBgColor lipgloss.TerminalColor) string {
    // 预计算新的 24-bit 背景色序列
    r, g, b := getColorRGB(newBgColor)
    newBg := fmt.Sprintf("48;2;%d;%d;%d", r, g, b)
    
    // 用正则匹配所有 ANSI 转义序列
    return ansiEscape.ReplaceAllStringFunc(input, func(seq string) string {
        // 解析序列，移除原有背景色，插入新背景色
        // 处理 "48;5;N" (256色) 和 "48;2;R;G;B" (真彩色)
        // ...
    })
}
```

这解决了代码块渲染中的一个经典问题：语法高亮引擎输出的背景色与终端不匹配。

## 图标与 Unicode 符号

`/Users/zhushanwen/GitApp/opencode-ai/internal/tui/styles/icons.go`

```go
const (
    OpenCodeIcon string = "⌬"      // 品牌图标（六边形带三角）
    CheckIcon    string = "✓"      // 成功标记
    ErrorIcon    string = "✖"      // 错误标记
    WarningIcon  string = "⚠"      // 警告标记
    LoadingIcon  string = "⟳"      // 加载旋转器
    DocumentIcon string = "🖼"      // 文档/附件图标
)
```

这些 Unicode 符号提供了比 ASCII 更丰富的视觉反馈，但也要求终端支持 UTF-8 和合适的字体。

## 配置驱动的主题选择

主题配置存储在 `.opencode.json` 的 `tui.theme` 字段：

```json
{
  "tui": {
    "theme": "catppuccin"
  }
}
```

### 启动时的主题加载

```go
// config/config.go
func setDefaults(debug bool) {
    viper.SetDefault("tui.theme", "opencode")  // 默认品牌主题
}
```

启动流程：
1. Viper 加载配置文件，读取 `tui.theme` 值
2. 应用通过 `theme.SetTheme(config.TUI.Theme)` 设置主题
3. 所有组件通过 `theme.CurrentTheme()` 获取当前主题

### 运行时切换

主题对话框发送 `ThemeChangedMsg` 后，所有监听该消息的组件会重新渲染：

```go
// editor.go - 编辑器响应主题切换
case dialog.ThemeChangedMsg:
    m.textarea = CreateTextArea(&m.textarea)  // 重建编辑器样式
```

**设计观察**：编辑器选择了"重建"而非"增量更新"策略，因为 textarea 的样式在创建时固化，运行时切换主题需要重新实例化。这是一个合理的 tradeoff——主题切换是低频操作，重建的开销可忽略。

## 8 个内置主题一览

| 主题 | 风格 | 主色 | 适用场景 |
|------|------|------|----------|
| `opencode` | 品牌定制 | 暗色橙金 `#fab283` / 亮色蓝 `#3b7dd8` | 默认、品牌一致性 |
| `catppuccin` | 社区流行 | 暗色 Mocha 蓝 / 亮色 Latte 蓝 | 喜欢柔和配色的用户 |
| `dracula` | 经典暗色 | 暗色紫 `#bd93f9` | 喜欢吸血鬼风格 |
| `gruvbox` | 复古暖色 | 暗色蓝亮 `#83a598` | 喜欢暖色调的用户 |
| `monokai` | 编辑器经典 | 暗色绿/黄 | Sublime Text 用户怀旧 |
| `onedark` | Atom 风格 | 暗色蓝紫 | Atom/VS Code 用户 |
| `tokyonight` | 夜间风格 | 暗色蓝青 | 夜间编码场景 |
| `flexoki` | 柔化配色 | 暗色暖调 | 护眼需求 |
| `tron` | 科幻风格 | 暗色青蓝 | 喜欢 TRON 电影美学 |

每个主题都定义了完整的 57 个颜色值，包括 Diff 视图、Markdown 渲染和语法高亮的所有颜色。

## 设计评价

### 优点

1. **接口驱动设计**：Theme 接口定义了所有需要的颜色语义，新增主题只需实现接口即可
2. **零配置发现**：`init()` 自注册 + 全局管理器，无需手动注册表
3. **明暗自适应**：`AdaptiveColor` 确保主题在任意终端环境下都可用
4. **持久化**：主题切换自动写入配置文件，下次启动保持选择
5. **完整覆盖**：从按钮颜色到 Diff 高亮再到语法着色，57 个颜色值覆盖了所有视觉元素

### 可改进之处

1. **主题继承**：当前每个主题完全独立定义 57 个颜色，无法基于已有主题微调。可以引入主题继承/覆盖机制
2. **热重载粒度**：主题切换时部分组件需要完全重建（如 textarea），理想情况下应该支持运行时样式增量更新
3. **缺少主题预览**：切换主题时无法预览效果，选择后才应用。可以先预览再确认
4. **自定义主题支持**：目前主题只能编译时内置，不支持用户自定义 JSON 主题配置
