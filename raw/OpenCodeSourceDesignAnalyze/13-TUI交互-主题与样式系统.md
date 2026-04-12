# OpenCode TUI 交互 - 主题与样式系统

## 整体架构

主题与样式系统分为三个层次：Theme 层定义颜色语义，Manager 层管理主题注册与切换，Styles 层封装可复用的 Lipgloss 样式工厂函数。

```mermaid
graph TD
    A[Theme 接口 - 57个颜色方法] --> B[BaseTheme - 字段+默认实现]
    B --> C[OpenCodeTheme]
    B --> D[CatppuccinTheme]
    B --> E[DraculaTheme]
    B --> F[其余6个内置主题]
    B --> G[Manager - 全局管理器]
    G --> H[RegisterTheme]
    G --> I[SetTheme]
    G --> J[CurrentTheme]
    G --> K[AvailableThemes]
    A --> L[Styles 工厂层]
    L --> M[BaseStyle Bold Border等]
    L --> N[颜色快捷访问函数]
    L --> O[Markdown渲染配置]
    L --> P[背景色强制替换]
```

核心源文件：
- `internal/tui/theme/theme.go` -- Theme 接口与 BaseTheme 实现
- `internal/tui/theme/manager.go` -- 全局主题管理器
- `internal/tui/theme/{opencode,catppuccin,dracula,...}.go` -- 各内置主题
- `internal/tui/styles/styles.go` -- 样式工厂函数
- `internal/tui/styles/markdown.go` -- Markdown 渲染的主题适配
- `internal/tui/styles/background.go` -- ANSI 背景色替换
- `internal/tui/styles/icons.go` -- Unicode 图标常量
- `internal/tui/components/dialog/theme.go` -- 主题选择对话框

## Theme 接口设计

### 语义化颜色分类

Theme 接口定义了 57 个方法，按语义分为 7 组。每组颜色服务于特定的 UI 场景。

**基础色（3 个）**：Primary、Secondary、Accent。用于按钮、高亮、链接等核心交互元素。

**状态色（4 个）**：Error、Warning、Success、Info。语义明确，任何主题都必须为这四种状态提供可区分的颜色。

**文本色（3 个）**：Text（常规）、TextMuted（次要信息）、TextEmphasized（强调内容）。三级灰度区分信息层次。

**背景色（3 个）**：Background（主背景）、BackgroundSecondary（次背景/卡片背景）、BackgroundDarker（最深背景/状态栏）。

**边框色（3 个）**：BorderNormal（常规边框）、BorderFocused（聚焦边框）、BorderDim（弱化边框）。边框颜色的变化是用户感知焦点状态的关键线索。

**Diff 视图色（12 个）**：Diff 视图是最颜色密集的 UI 场景。包含前景色（Added、Removed、Context、HunkHeader）、高亮色（HighlightAdded、HighlightRemoved）、背景色（AddedBg、RemovedBg、ContextBg）和行号背景色（AddedLineNumberBg、RemovedLineNumberBg）加上行号前景色（LineNumber）。总计 12 个颜色覆盖了代码 Diff 的所有视觉元素。

**Markdown 渲染色（14 个）**：覆盖文档正文、标题、链接（Link + LinkText 两个颜色）、代码（Code + CodeBlock 分开）、引用、强调、加粗、分隔线、列表（Item + Enumeration 分开）、图片（Image + ImageText 分开）。

**语法高亮色（9 个）**：Comment、Keyword、Function、Variable、String、Number、Type、Operator、Punctuation。对应 Chroma 语法高亮引擎的主要 token 类型。

### AdaptiveColor：明暗双模式

所有方法返回 `lipgloss.AdaptiveColor` 而非简单的 hex 字符串：

```go
type AdaptiveColor struct {
    Light string  // 浅色终端背景下的颜色
    Dark  string  // 深色终端背景下的颜色
}
```

Lipgloss 在运行时通过 `lipgloss.HasDarkBackground()` 检测终端背景明暗，自动选择对应值。这意味着每个主题天然支持两种终端环境，无需额外配置。

### BaseTheme 的嵌入组合模式

BaseTheme 使用 Go 经典的嵌入组合模式来消除 57 个方法的重复实现：

```go
type BaseTheme struct {
    PrimaryColor       lipgloss.AdaptiveColor
    SecondaryColor     lipgloss.AdaptiveColor
    // ... 57 个颜色字段
}

func (t *BaseTheme) Primary() lipgloss.AdaptiveColor { return t.PrimaryColor }
// ... 57 个方法的默认实现
```

具体主题只需嵌入 BaseTheme 并填充字段即可完成接口实现。这种模式的关键价值：如果某个主题需要动态计算颜色（而非静态值），可以覆写对应方法。不过在当前实现中，所有主题都使用静态值，没有覆写的场景。

## 主题管理器

### 全局单例 + init() 自注册

Manager 采用包级全局变量 `globalManager`，配合读写锁 `sync.RWMutex` 保证线程安全。

每个主题文件在 `init()` 函数中自动注册：

```go
// catppuccin.go
func init() {
    RegisterTheme("catppuccin", NewCatppuccinTheme())
}
```

这实现了"零配置发现"——编译时所有主题自动注册到管理器，运行时只需调用 `AvailableThemes()` 即可获取列表。新增主题只需添加一个文件，无需修改任何注册表或配置。

第一个注册的主题自动成为默认主题（当 `currentName` 为空时，`RegisterTheme` 会将其设为默认值）。由于 Go 的 `init()` 执行顺序依赖文件名排序，而 `opencode.go` 按字母序排在前面，OpenCode 品牌主题会成为默认主题。

### 主题排序

`AvailableThemes()` 返回的列表中，"opencode" 始终排在首位，其余按字母序排列。这是品牌优先级的体现。

### 主题切换的副作用

`SetTheme` 做了两件关键的事：

1. `delete(styles.Registry, "charm")` -- 清除 Chroma 语法高亮库的默认注册样式，确保后续语法高亮使用自定义主题颜色而非 Chroma 内置样式。
2. 调用 `updateConfigTheme(name)` 将选择持久化到配置文件（通过 `config.UpdateTheme`），下次启动自动加载。

即使配置文件写入失败，主题切换仍然生效——错误只被记录为 Warning，不会阻塞操作。

## 样式工厂层

### 三类工厂函数

`internal/tui/styles/styles.go` 提供了三类工厂函数：

**基础样式**：`Regular()`（空白样式）、`BaseStyle()`（主题背景+前景）、`Bold()`、`Padded()`。组件以这些为基础样式进行链式定制。

**边框样式**：`Border()`、`ThickBorder()`、`DoubleBorder()`、`FocusedBorder()`、`DimBorder()`。五种边框变体对应不同的视觉状态。每种都使用主题对应的边框颜色。

**颜色快捷访问**：`PrimaryColor()`、`ErrorColor()`、`TextMutedColor()` 等 12 个函数。直接返回当前主题的 `AdaptiveColor`，省去组件中重复调用 `theme.CurrentTheme()` 的代码。

所有工厂函数在每次调用时都查询 `theme.CurrentTheme()`。这是一种"查询即用"的设计——不缓存样式对象，保证主题切换后立即获取新颜色。由于 TUI 渲染频率远低于 60fps，这个开销可忽略。

### 组件中的使用模式

组件通过工厂函数获取基础样式，再链式定制：

```go
t := theme.CurrentTheme()
allowStyle := styles.BaseStyle().
    Background(t.Primary()).
    Foreground(t.Background()).
    Padding(0, 1)
allowButton := allowStyle.Render("Allow (a)")
```

BaseStyle 提供了主题的默认背景和前景，组件在此基础上覆盖特定属性。

## Markdown 渲染适配

`internal/tui/styles/markdown.go` 是主题系统最复杂的桥接层——将 Theme 的 57 个语义颜色映射到 Glamour（终端 Markdown 渲染器）的 `ansi.StyleConfig` 结构。

### 颜色转换桥接

Glamour 接受字符串颜色值，而主题使用 `AdaptiveColor`。`adaptiveColorToString` 函数是核心桥接：

```go
func adaptiveColorToString(color lipgloss.AdaptiveColor) string {
    if lipgloss.HasDarkBackground() {
        return color.Dark
    }
    return color.Light
}
```

每次渲染时，根据终端背景选择正确的颜色值。

### 语法高亮的 token 映射

Chroma 语法高亮引擎定义了远多于 Theme 接口的 token 类型。Markdown 渲染配置中将多个 Chroma token 映射到同一个主题颜色：

- `Keyword`、`KeywordReserved`、`KeywordNamespace`、`NameTag`、`CommentPreproc`、`LiteralStringEscape` -- 全部映射到 `SyntaxKeyword()`
- `Name`、`NameBuiltin`、`NameConstant` -- 全部映射到 `SyntaxVariable()`
- `NameAttribute`、`NameDecorator`、`NameFunction` -- 全部映射到 `SyntaxFunction()`
- `NameClass`、`KeywordType` -- 全部映射到 `SyntaxType()`

这种多对一映射简化了主题定义（9 个语法色而非 20+），代价是某些 token 类型无法独立定制。不过在实际效果上，9 种颜色足以区分代码的主要结构元素。

### ANSI 背景色强制替换

`background.go` 中的 `ForceReplaceBackgroundWithLipgloss` 解决了一个经典问题：Chroma 语法高亮引擎会输出自己的 ANSI 背景色序列，可能与主题背景不一致。

该函数通过正则匹配所有 ANSI 转义序列，移除原有的背景色指令（`48;5;N` 256 色和 `48;2;R;G;B` 真彩色），替换为主题指定的背景色。实现中对 token 解析做了手工优化，避免正则开销，直接按字符扫描。

## 主题选择对话框

`internal/tui/components/dialog/theme.go` 实现了运行时主题切换的 UI 交互。

### 交互设计

对话框是一个简单的列表选择器：上下键（或 j/k）移动光标，Enter 确认选择，Escape 关闭。选中项使用主题 Primary 色作为背景、主题 Background 色作为前景（反色显示），未选中项使用常规样式。

如果用户选择的主题与当前主题相同，直接关闭对话框而不触发切换。

### 消息传播

确认选择后，对话框发送 `ThemeChangedMsg`，携带新主题名称。各组件通过 Bubble Tea 的 Update 函数监听此消息并重新渲染：

```go
case dialog.ThemeChangedMsg:
    m.textarea = CreateTextArea(&m.textarea)  // 重建编辑器
```

编辑器组件选择了"重建"而非"增量更新"策略——textarea 的样式在创建时固化，运行时切换主题需要重新实例化。主题切换是低频操作，重建开销可忽略。

## 9 个内置主题

| 主题 | 暗色背景 | 主色（暗） | 配色来源 |
|------|---------|-----------|---------|
| opencode | `#212121` | 橙金 `#fab283` | 品牌定制 |
| catppuccin | `#212121` | 蓝 `#89b4fa` | Catppuccin Mocha/Latte 官方 Go 库 |
| dracula | `#282a36` | 紫 `#bd93f9` | Dracula 官方色板 |
| gruvbox | `#282828` | 蓝 `#83a598` | Gruvbox 官方色板（64 个命名常量） |
| monokai | `#2d2a2e` | 青 `#78dce8` | Monokai Pro |
| onedark | `#282c34` | 蓝 `#61afef` | Atom One Dark |
| tokyonight | `#222436` | 蓝 `#82aaff` | Tokyo Night |
| flexoki | `#100F0F` | 蓝 `#4385BE` | Flexoki（44 个命名常量） |
| tron | `#0c141f` | 青 `#00d9ff` | TRON 电影美学 |

### 配色来源的两种模式

**使用官方库**：Catppuccin 主题通过 `github.com/catppuccin/go` 库获取颜色值（`mocha.Blue().Hex`），保证与上游色板完全同步。

**硬编码命名常量**：Gruvbox 和 Flexoki 主题将官方色板定义为 `const` 常量（Gruvbox 定义了 64 个、Flexoki 定义了 44 个），然后引用这些常量。这样做的好处是颜色值有语义化的名称（如 `gruvboxDarkBlueBright`、`flexokiBlue400`），可读性优于直接写 hex 值。

**直接硬编码**：其余主题在 `New*Theme()` 函数内定义局部变量（如 `darkBackground := "#212121"`），只在函数内可见。

### 社区主题与品牌背景的适配

Catppuccin 主题的暗色背景使用了 `#212121` 而非 Mocha 原生的 `#1e1e2e`，与 OpenCode 默认背景一致。Diff 视图颜色也复用了 OpenCode 的默认值而非 Catppuccin 的色板。这反映了社区主题集成中的一个设计取舍：在保留社区主题核心风格的同时，关键背景色需要与产品整体视觉保持一致。

### 明暗配对的差异化程度

不同主题对明暗模式的支持深度不同：

- **Flexoki** 最严谨：暗色用 400 系列色板，亮色用 600 系列，两套色板都是官方定义的。
- **Dracula** 和 **Tron** 承认自己是"primarily a dark theme"，亮色模式是"approximation"——基于暗色值推算的近似值。
- **OpenCode** 品牌主题在暗色/亮色下使用了不同的主色（暗色橙金 vs 亮色蓝），体现了品牌在两种环境下的差异化表达。

## 图标常量

`internal/tui/styles/icons.go` 定义了 10 个 Unicode 图标常量。品牌图标使用 `⌬`（六边形带三角），状态图标使用标准 Unicode 符号（`✓`、`✖`、`⚠` 等）。这要求终端支持 UTF-8 和合适的字体渲染。

## 设计精妙之处

1. **语义化颜色接口**：57 个方法按 UI 场景命名（而非 `Color1`、`Color2`），组件代码自解释。新增主题时只需为每个语义槽填色，不需要理解组件的内部实现。

2. **init() 自注册 + 零配置发现**：新增主题只需添加一个实现了 Theme 接口的文件，编译后自动可用。不需要维护注册表，不需要修改入口代码。

3. **AdaptiveColor 全局双模式**：每个颜色天然支持明暗终端，而非维护两套主题。这个决策的收益远大于代价——57 个颜色字段 * 2 个值 = 114 个颜色定义，换来的是所有主题在所有终端环境下都可用。

4. **Markdown 语法高亮的多对一映射**：Chroma 20+ 种 token 类型映射到 9 种主题颜色，大幅降低主题定义的工作量，同时保持足够的视觉区分度。

5. **背景色强制替换**：解决了语法高亮引擎与主题背景色冲突的经典问题，实现中对性能做了字符级扫描优化。

## 局限

1. **无法继承/覆盖**：每个主题完全独立定义 57 个颜色值。如果用户只想微调 OpenCode 主题的主色，必须复制整个文件。引入主题继承机制（"基于 X 主题，只修改 Y 颜色"）可以降低自定义门槛。

2. **不支持用户自定义主题**：所有主题都是编译时内置的，不支持用户通过 JSON/YAML 配置文件定义主题。要添加新主题必须修改源码重新编译。

3. **无主题预览**：切换主题时无法预览效果，确认后才生效。理想流程是选中即预览、Escape 取消回滚。

4. **样式无缓存**：每次调用 `BaseStyle()` 等工厂函数都会重新查询主题并构造新的 `lipgloss.Style` 对象。在当前场景下影响可忽略，但如果未来组件数量大幅增长，可以考虑缓存机制。

5. **Diff 颜色复用**：部分主题（Catppuccin、OneDark）的 Diff 视图颜色直接复用了 OpenCode 默认值，没有使用自己色板的对应色。这降低了主题的视觉一致性——Diff 视图看起来可能与主题整体风格脱节。
