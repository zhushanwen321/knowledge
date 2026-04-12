# 19 - 辅助模块：Diff 算法与文件工具

## 概览

OpenCode 的 diff 和文件工具模块构成了 AI 编辑代码的核心基础设施。diff 包承担两个独立职责：统一差异的解析与渲染（面向 TUI 展示）和自定义补丁格式的解析与应用（面向 AI 编辑）。fileutil 包提供文件搜索和过滤能力，completions 包在此基础上实现 TUI 中的文件路径补全。

这三个模块的协作链路：AI 通过 Patch 工具提交补丁文本 → diff 包解析并应用 → 变更通过 diff 渲染后展示在 TUI 的权限确认对话框中。fileutil 和 completions 则独立服务于文件搜索和路径补全场景。

## 一、Diff 展示层：统一差异解析与渲染

源码：`internal/diff/diff.go`

### 1.1 数据模型：行号双轨制

```go
type DiffLine struct {
    OldLineNo int       // 旧文件行号，added 行为 0
    NewLineNo int       // 新文件行号，removed 行为 0
    Kind      LineType  // Context / Added / Removed
    Content   string
    Segments  []Segment // 行内差异高亮段
}
```

`OldLineNo` 和 `NewLineNo` 同时存在的"双轨制"设计，使得并排渲染时左右两列能独立追踪各自的行号。Context 行两个行号都有值，Added 行 `OldLineNo=0`，Removed 行 `NewLineNo=0`。这种设计避免了后续渲染阶段的行号回溯计算。

### 1.2 统一差异解析器

`ParseUnifiedDiff` 将标准 unified diff 文本解析为 `DiffResult` 结构。解析逻辑分四个阶段：

1. **文件头识别**：匹配 `--- a/` 和 `+++ b/` 行，提取新旧文件名
2. **Hunk 头解析**：通过正则 `^@@ -(\d+),?(\d*) \+(\d+),?(\d*) @@` 提取起始行号和行数
3. **行分类**：根据首字符 `+`/`-`/空字符串 将行标记为 Added/Removed/Context
4. **行号推进**：Added 行只推进 `newLine`，Removed 行只推进 `oldLine`，Context 行两个都推进

解析器对空行做了特殊处理——当 `len(line) == 0` 时标记为 Context 行而非跳过，保证空行在 diff 展示中正确呈现。

### 1.3 行内差异高亮

`HighlightIntralineChanges` 在 Removed+Added 连续行对上执行字符级 diff：

```text
Removed: fmt.Println("old")
Added:   fmt.Println("new")
         ^^^^^^^^^^^^^^^^ --- 相同部分
                        ^^^ --- 差异部分，高亮显示
```

实现使用 Google diff-match-patch 算法（`sergi/go-diff` 库），执行三轮清理：

1. **DiffCleanupSemantic**：按语义边界（单词、标识符）合并碎片化的字符级差异
2. **DiffCleanupMerge**：合并相邻的同类操作（连续的 Insert 或 Delete）
3. **DiffCleanupEfficiency**：将小差异块合并为更大的块，避免过度碎片化

三轮清理的策略是将字符精确匹配逐步抽象为人类可理解的语义差异。输出为 `Segment` 数组，记录每个差异段的起止位置和类型。

一个值得关注的设计选择：`oldLine.Segments` 和 `newLine.Segments` 共享**同一个 segments 切片引用**。这在 `applyHighlighting` 中需要根据 `segmentType` 参数区分处理——removed 侧只处理 `LineRemoved` 类型的 segment，added 侧只处理 `LineAdded` 类型的。共享引用避免了数据复制，但增加了调用方的理解负担。

### 1.4 语法高亮的 ANSI 合成

这是 diff 渲染中技术难度最高的部分。问题在于：语法高亮（Chroma）已经在文本中插入了 ANSI 转义序列，行内差异高亮需要在此基础上叠加前景/背景色。

`applyHighlighting` 的解决方案：

1. **扫描所有 ANSI 序列的位置**：用正则 `\\x1b(?:[@-Z\\-_]|\\[[0-9?]*(?:;[0-9?]*)*[@-~])` 匹配
2. **建立可见字符位置到 ANSI 序列的映射**：每个可见字符位置记录其"当前生效的"ANSI 序列
3. **在 segment 范围内叠加高亮色**：插入 `ESC[38;2;R;G;Bm`（前景）和 `ESC[48;2;R;G;Bm`（背景）
4. **segment 结束后恢复原始序列**：重置前背景色，然后重写原始 ANSI 序列恢复语法高亮

```text
原始: [语法高亮ANSI][正常文本][语法高亮ANSI][更多文本]
叠加: [语法高亮ANSI][正常文本][差异高亮ANSI][差异文本][重置][恢复语法高亮ANSI][更多文本]
```

前景色使用主题背景色（`theme.Background()`），背景色使用 diff 高亮色。这种"以背景色为前景色"的做法确保了 diff 高亮区域内的文字在彩色背景上仍然可读。

### 1.5 主题适配的语法高亮

`SyntaxHighlight` 不是使用 Chroma 预定义主题，而是在运行时动态生成 XML 主题定义。主题中 70+ 个语法着色条目全部从 `theme.CurrentTheme()` 的配色方案中取值，确保 diff 展示中的语法高亮与 TUI 整体主题完全一致。

同时通过 `chroma.StyleBuilder.Transform` 强制覆盖所有 token 类型的背景色为传入的 `bg` 参数（即 diff 行的背景色——removed 行用红色背景，added 行用绿色背景），使得语法高亮不会破坏 diff 的行背景着色。

### 1.6 并排渲染管线

```text
ParseUnifiedDiff → HighlightIntralineChanges → pairLines → renderLeftColumn/renderRightColumn
```

`pairLines` 将扁平的 DiffLine 列表转换为左右配对结构。配对规则：
- Removed + Added 连续行 → 左右各一列
- 单独的 Removed → 左有右空
- 单独的 Added → 左空右有
- Context → 左右相同

`renderLeftColumn` 和 `renderRightColumn` 各自处理单列的完整渲染管线：行号格式化 → 类型标记 → 语法高亮 → 行内差异叠加 → 宽度截断。超长行用 `...` 省略号截断，省略号的样式也跟随行类型着色。

## 二、Patch 引擎：自定义补丁格式

源码：`internal/diff/patch.go`

### 2.1 补丁格式语法

OpenCode 定义了一种面向 AI 的自定义补丁格式：

```text
*** Begin Patch
*** Add File: newfile.go
+package main
+func main() {}
*** Update File: existing.go
@@ func hello() {
-    fmt.Println("old")
+    fmt.Println("new")
@@
*** Delete File: old.go
*** End Patch
```

三种操作类型：
- **Add File**：创建新文件，`+` 前缀行为内容
- **Update File**：更新已有文件，`@@ context @@` 定位变更位置，`-` 删除行，`+` 插入行
- **Delete File**：删除文件，无额外内容

这种格式与标准 unified diff 的区别在于：它不使用行号定位，而是依赖上下文行（context lines）在文件中搜索匹配位置。这更适合 AI 场景——LLM 无法可靠地输出精确行号，但能输出代码上下文。

### 2.2 解析器架构

```mermaid
graph TB
    A[补丁文本] --> B[TextToPatch]
    B --> C[Parser.Parse]
    C --> D[parseUpdateFile]
    C --> E[parseAddFile]
    C --> F[parseDeleteFile]
    D --> G[peekNextSection]
    D --> H[findContext]
    H --> I[findContextCore]
    I --> J[tryFindMatch - 精确]
    I --> K[tryFindMatch - TrimRight]
    I --> L[tryFindMatch - TrimSpace]
```

`Parser` 是一个有状态的逐行解析器，维护当前行索引 `index` 和累计模糊度 `fuzz`。解析 Update File 时的核心流程：

1. 读取 `@@ ` 后的上下文行，在文件中搜索匹配位置（`findContext`）
2. `peekNextSection` 预扫描下一个 section，收集 old 行和变更块（Chunk）
3. 每个 Chunk 记录 `OrigIndex`（在原始文件中的起始行索引）、`DelLines`（待删除行）、`InsLines`（待插入行）
4. 重复直到遇到文件结束标记或下一个文件操作

### 2.3 三级模糊匹配

`findContextCore` 实现了三级渐进式匹配策略：

| 级别 | 匹配规则 | fuzz 值 | 场景 |
|------|---------|---------|------|
| 1 | `a == b`（精确匹配） | 0 | AI 输出的上下文行与文件完全一致 |
| 2 | `TrimRight(a) == TrimRight(b)` | 1 | 行尾空白差异（tab vs space） |
| 3 | `TrimSpace(a) == TrimSpace(b)` | 100 | 缩进差异（AI 生成时忽略缩进） |

`tryFindMatch` 是匹配的具体执行者——从 `start` 位置开始线性扫描文件行，对每个位置检查连续的 context 行是否全部匹配。

`findContext` 在 `findContextCore` 之上增加了 EOF 处理：当 `eof=true` 时，先尝试从文件末尾匹配（因为 `*** End of File` 标记意味着 context 在文件尾部），匹配失败再从 `start` 位置搜索，并附加 10000 的 fuzz 惩罚值。

### 2.4 @@ 上下文行的双重搜索

`parseUpdateFile` 中对 `@@ ` 上下文行的搜索有一个值得注意的"四轮扫描"设计：

```text
第1轮：fileLines[0:index] 中精确匹配
第2轮：fileLines[index:] 中精确匹配
第3轮：fileLines[0:index] 中 TrimSpace 匹配（fuzz++）
第4轮：fileLines[index:] 中 TrimSpace 匹配（fuzz++）
```

先搜索已处理区域再搜索未处理区域，这个顺序是为了处理 `@@` 上下文行指向文件前面部分的情况（虽然不常见）。但这个搜索与 `findContext` 的搜索存在功能重叠——两者都对同一文件做模糊匹配。在实际运行中，`@@` 行搜索确定大致位置，`findContext` 在此基础上精确定位 chunk 的起始行。

### 2.5 Commit 生成与应用

补丁应用的三层抽象：

```mermaid
graph LR
    A[Patch - 补丁结构] --> B[Commit - 文件变更集]
    B --> C[ApplyCommit - 执行变更]
```

**Patch → Commit**（`PatchToCommit`）：将 Chunk 序列转换为每个文件的完整新内容。对 Update 操作，`getUpdatedFile` 按顺序遍历 Chunk，将原始行复制到目标，遇到 Chunk 时跳过 DelLines、插入 InsLines。

**Commit → 文件系统**（`ApplyCommit`）：通过回调函数执行 I/O。`writeFn` 写文件，`removeFn` 删文件。这种设计使得测试时可以注入内存实现，也允许调用方在写入前做额外的路径处理（如补丁工具中将相对路径转为绝对路径）。

**Move 支持**：Update 操作支持 `*** Move to: new/path` 语法。实现上是写入新路径 + 删除旧路径，而非 `os.Rename`——因为文件内容可能同时被修改，rename 再 overwrite 不如直接 write + remove 原子性好。

### 2.6 安全边界设计

`ProcessPatch` 是面向外部调用的便捷函数，串联 `TextToPatch → PatchToCommit → ApplyCommit` 全流程。它设置了明确的安全边界：

- **格式校验**：必须以 `*** Begin Patch` 开头
- **fuzz 拒绝**：`fuzz > 0` 直接返回错误，不应用模糊匹配的补丁

但补丁工具（`patch.go` 在 `tools` 包中）的实现**放宽了这个限制**——它将 fuzz 阈值从 0 提高到 3：

```go
// tools/patch.go
if fuzz > 3 {
    return NewTextErrorResponse("patch contains fuzzy matches...")
}
```

这是一个务实的选择：AI 生成的补丁经常有轻微的空白差异，fuzz <= 3 的匹配仍然足够可靠，完全拒绝会显著降低 Patch 工具的可用性。

### 2.7 补丁工具的额外防护

补丁工具在调用 diff 包之前，还执行了多层前置检查：

1. **读取验证**：`IdentifyFilesNeeded` 提取所有需要更新的文件路径，检查每个文件是否已被 `FileRead` 工具读取过（`getLastReadTime` 非零）
2. **修改时间检测**：比较文件修改时间和最后读取时间，如果文件在读取后被外部修改则拒绝
3. **存在性检查**：Add 操作检查文件不存在，Update/Delete 检查文件存在
4. **路径验证**：拒绝目录路径，只允许文件路径

这些检查在 diff 包之外，由工具层实现，构成了"读取-验证-修改"的完整安全链。

## 三、文件工具函数

源码：`internal/fileutil/fileutil.go`

### 3.1 工具检测与降级

```go
var (
    rgPath  string  // ripgrep 路径
    fzfPath string  // fzf 路径
)

func init() {
    rgPath, _ = exec.LookPath("rg")
    fzfPath, _ = exec.LookPath("fzf")
}
```

启动时一次性检测 `rg` 和 `fzf` 的可用性，缓存路径。后续通过 `GetRgCmd` 和 `GetFzfCmd` 构建命令实例——如果工具不可用则返回 nil，调用方据此选择降级方案。不强制依赖，不启动失败，只记录警告。

### 3.2 文件搜索的两级回退

fileutil 本身提供两级搜索能力：

1. **ripgrep**（`GetRgCmd`）：构建 `rg --files -L --null [--glob pattern]` 命令。`--files` 模式只列出文件路径，`--null` 用 NUL 分隔输出便于解析，`-L` 跟随符号链接
2. **doublestar**（`GlobWithDoublestar`）：纯 Go 实现的 glob 匹配，使用 `bmatcuk/doublestar` 库支持 `**` 递归通配符

`GlobWithDoublestar` 的设计要点：
- 使用 `os.DirFS` 适配 `io/fs` 接口
- 结果按修改时间倒序排列——最近修改的文件排在前面
- 预分配 `limit*2` 容量，超过时截断到 `limit`

### 3.3 路径过滤规则

`SkipHidden` 维护两个过滤层：

1. **隐藏文件**：`filepath.Base(path)` 以 `.` 开头
2. **常见忽略目录**：硬编码的 map，包含 `node_modules`、`vendor`、`.git`、`__pycache__` 等 20 个目录

匹配逻辑是检查路径的每个组成部分（`strings.Split` 按 `os.PathSeparator`），任意一个部分命中忽略列表则跳过。这比解析 `.gitignore` 更简单直接，缺点是无法识别项目特定的忽略规则。

### 3.4 Glob 工具中的搜索策略

LLM 工具层的 `globFiles` 函数展示了 fileutil 在实际使用中的回退策略：

```go
func globFiles(pattern, searchPath string, limit int) ([]string, bool, error) {
    cmdRg := fileutil.GetRgCmd(pattern)
    if cmdRg != nil {
        matches, err := runRipgrep(cmdRg, searchPath, limit)
        if err == nil {
            return matches, ...
        }
        // rg 失败时降级到 doublestar
    }
    return fileutil.GlobWithDoublestar(pattern, searchPath, limit)
}
```

ripgrep 优先，失败时降级到 doublestar。与 completions 模块的四级回退不同，这里只需要两级——因为 glob 工具不需要 fzf 的模糊搜索能力，rg 的 glob 过滤已经足够。

## 四、补全系统

源码：`internal/completions/files-folders.go`

### 4.1 四级文件搜索回退

completions 模块实现了最完整的回退链：

| 级别 | 可用工具 | 方案 | 性能 |
|------|---------|------|------|
| 1 | rg + fzf | rg 枚举文件 → 管道传递给 fzf --filter | 最优 |
| 2 | 仅 rg | rg 枚举 → Go fuzzy.Find | 好 |
| 3 | 仅 fzf | doublestar 枚举 → fzf --filter | 中等 |
| 4 | 无 | doublestar 枚举 → Go fuzzy.Find | 最慢 |

第 1 级的 rg → fzf 管道实现值得注意：

```go
cmdRg := fileutil.GetRgCmd("")
cmdFzf := fileutil.GetFzfCmd(query)

rgPipe, _ := cmdRg.StdoutPipe()
cmdFzf.Stdin = rgPipe

cmdFzf.Start()   // 先启动 fzf（消费者）
cmdRg.Run()      // 再运行 rg（生产者）
cmdFzf.Wait()    // 等待 fzf 处理完毕
```

fzf 的 `--read0` 和 `--print0` 参数配合 rg 的 `--null` 输出，使用 NUL 字节分隔。`processNullTerminatedOutput` 负责将 NUL 分隔的输出解析为路径列表，并过滤掉隐藏路径。

### 4.2 补全提供者接口

`filesAndFoldersContextGroup` 实现了 `dialog.CompletionProvider` 接口，三个方法：

- `GetId()`：返回 `"file"`，作为触发前缀
- `GetEntry()`：返回顶层补全项 "Files & Folders"
- `GetChildEntries(query)`：根据查询字符串返回匹配的文件列表

当用户在 TUI 对话框中输入触发词时，对话框组件调用 `GetChildEntries` 获取候选列表。结果中每个文件路径同时作为 Title 和 Value，点击后直接插入路径到输入框。

## 五、与其他模块的集成

### 5.1 diff 在 Edit/Write/Patch 工具中的使用

三个文件编辑工具都使用 `diff.GenerateDiff` 生成变更预览：

| 工具 | 调用时机 | 用途 |
|------|---------|------|
| Edit | 编辑后 | 生成 diff 文本，统计增删行数 |
| Write | 写入后 | 同上 |
| Patch | 解析后 | 为每个 FileChange 生成 diff，用于权限请求 |

diff 文本传入 `EditPermissionsParams.Diff`，在权限确认对话框中通过 `diff.FormatDiff` 渲染为并排视图。

### 5.2 diff 在 TUI 中的消费方

```mermaid
graph TB
    A[工具层] -->|GenerateDiff| B[EditPermissionsParams.Diff]
    B --> C[权限确认对话框]
    C -->|FormatDiff| D[并排 diff 展示]
    
    E[消息气泡组件] -->|FormatDiff| F[编辑结果展示]
    
    G[侧边栏] -->|GenerateDiff| H[文件变更统计]
```

三处 TUI 组件消费 diff 输出：
1. **权限确认对话框**（`dialog/permission.go`）：缓存 diff 渲染结果（`GetOrSetDiff`），避免重复解析
2. **消息气泡**（`chat/message.go`）：对 Edit 工具的返回结果截断高度后渲染
3. **侧边栏**（`chat/sidebar.go`）：统计文件增删行数，不涉及渲染

### 5.3 fileutil 的跨模块使用

| 使用方 | 调用的函数 | 场景 |
|--------|-----------|------|
| completions | GetRgCmd, GetFzfCmd, GlobWithDoublestar, SkipHidden | TUI 文件路径补全 |
| Glob 工具 | GetRgCmd, GlobWithDoublestar, SkipHidden | LLM glob 文件搜索 |
| Grep 工具 | SkipHidden | LLM grep 搜索时过滤路径 |

## 六、设计精妙之处与局限

### 精妙之处

**1. 上下文行定位而非行号定位**

Patch 格式用 `@@ context @@` 替代行号。AI 无法可靠输出精确行号（尤其是长文件），但能输出代码上下文。这种设计将定位准确性的责任从"AI 记住行号"转移到"AI 理解代码内容"，更符合 LLM 的能力边界。

**2. 三层抽象的清晰分离**

`Patch → Commit → ApplyCommit` 将补丁解析、变更描述、I/O 执行三层解耦。`ApplyCommit` 使用回调函数而非直接操作文件系统，使得工具层能注入绝对路径转换、目录自动创建等逻辑，同时保持 diff 包本身的纯粹性。

**3. ANSI 合成的字符级精确处理**

`applyHighlighting` 在已有 ANSI 转义序列之上叠加 diff 高亮色，通过构建"可见字符位置 → ANSI 序列"的映射实现精确合成。这种处理在终端渲染中属于高难度操作——错误的 ANSI 序列会导致后续所有输出格式混乱。

**4. 四级搜索回退的完整性**

completions 模块的四级回退确保在任何环境下文件补全都可用。每个级别都是对上一级的降级替代，但功能等价。这种渐进式降级是 CLI 工具对待外部依赖的正确态度。

### 局限

**1. 线性扫描的匹配性能**

`findContextCore` 从 `start` 位置线性扫描文件。对于大文件（万行级别），当 AI 的上下文行指向文件末尾时，需要遍历整个文件。没有利用文件的局部性特征（如函数名、缩进层级）做启发式剪枝。

**2. 硬编码的忽略目录**

`SkipHidden` 的 20 个硬编码目录覆盖了常见项目，但无法识别项目特定的 `.gitignore` 规则。这意味着搜索结果可能包含构建产物或其他本应忽略的文件。

**3. @@ 行搜索与 findContext 的功能重叠**

`parseUpdateFile` 中的四轮 `@@` 上下文行搜索与后续 `findContext` 的搜索存在重叠。两者都对文件做模糊匹配，但匹配策略不完全一致（@@ 行只有精确和 TrimSpace 两级，findContext 有 TrimRight 中间级）。这种不一致可能导致匹配行为的微妙差异。

**4. Commit 中的 Move 实现缺乏原子性**

Update + Move 的实现是 `writeFn(newPath) + removeFn(oldPath)`，中间步骤失败会留下不一致状态（新文件已写入但旧文件未删除）。使用事务性写入（先写临时文件，rename 替换）会更可靠。
