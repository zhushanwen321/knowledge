# 09-LSP集成-文件监控与语言支持

> 对 OpenCode 项目中 WorkspaceWatcher 文件监控、语言识别系统、LSP 能力与 AI 工具集成的深度源码分析

---

## 1. 概述

OpenCode 的 LSP 集成不仅仅是"启动一个语言服务器"。围绕 `WorkspaceWatcher`（约 1000 行）构建了一套完整的**文件感知系统**，它负责监听工作区文件变更、智能预加载关键文件、将变更传播给 LSP 服务器，并最终把 LSP 诊断信息反馈给 AI 工具。

整个系统形成了一条清晰的数据管线：

```text
文件系统变更 -> fsnotify 事件 -> WorkspaceWatcher 过滤/防抖 -> LSP 通知 -> 诊断缓存 -> AI 工具消费
```

## 2. 核心组件

| 组件 | 源码位置 | 职责 |
|------|---------|------|
| WorkspaceWatcher | `internal/lsp/watcher/watcher.go` | 文件监控、预加载、事件路由 |
| DetectLanguageID | `internal/lsp/language.go` | 文件扩展名到 LSP LanguageKind 映射 |
| ApplyWorkspaceEdit | `internal/lsp/util/edit.go` | 执行 LSP 服务器请求的文件编辑 |
| diagnostics 工具 | `internal/llm/tools/diagnostics.go` | AI 主动获取诊断信息 |
| view 工具 | `internal/llm/tools/view.go` | 文件查看时附带 LSP 诊断 |
| edit 工具 | `internal/llm/tools/edit.go` | 文件编辑后等待诊断反馈 |

## 3. 架构全景

```mermaid
graph TB
    subgraph "文件系统层"
        FS[项目工作区文件]
    end

    subgraph "监控层 watcher"
        FSN[fsnotify 事件监听]
        Reg[GlobPattern 注册匹配]
        Debounce[300ms 防抖]
        Exclude[排除过滤]
        Preload[智能预加载]
    end

    subgraph "LSP 通信层"
        Client[lsp.Client]
        DidChangeWatched[didChangeWatchedFiles]
        DidOpen[didOpen]
        DidChange[didChange]
    end

    subgraph "诊断缓存"
        DiagCache[diagnostics map]
        DiagHandler[publishDiagnostics handler]
    end

    subgraph "AI 工具层"
        ViewTool[View 工具]
        EditTool[Edit 工具]
        DiagTool[Diagnostics 工具]
    end

    FS --> FSN
    FSN --> Exclude
    Exclude --> Reg
    Reg --> Debounce
    Debounce --> Client
    Preload --> DidOpen
    Client --> DidChangeWatched
    Client --> DidChange
    Client --> DiagCache
    DiagHandler --> DiagCache
    DiagCache --> ViewTool
    DiagCache --> EditTool
    DiagCache --> DiagTool
```

## 4. 详细分析

以下各节展开分析核心设计细节：

- **文件监控架构**（第 4.1 节）—— WorkspaceWatcher 的分层事件处理
- **语言识别系统**（第 4.2 节）—— 从扩展名到 LanguageKind 的映射策略
- **LSP 与工具的集成**（第 4.3 节）—— View/Edit/Diagnostics 如何消费 LSP
- **设计精妙之处与局限**（第 5 节）

### 4.1 文件监控架构

#### 4.1.1 WatchWorkspace 主循环

`WatchWorkspace` 是整个监控系统的入口，建立 fsnotify watcher 后进入事件循环：

```go
func (w *WorkspaceWatcher) WatchWorkspace(ctx context.Context, workspacePath string) {
    watcher, _ := fsnotify.NewWatcher()
    // 递归添加所有目录到 watcher
    filepath.WalkDir(workspacePath, func(path string, d os.DirEntry, err error) error {
        if d.IsDir() && !shouldExcludeDir(path) {
            watcher.Add(path)
        }
    })
    // 事件循环
    for {
        select {
        case <-ctx.Done(): return
        case event := <-watcher.Events: /* 处理事件 */
        case err := <-watcher.Errors:   /* 记录错误 */
        }
    }
}
```

fsnotify 基于 OS 原生事件（macOS: kqueue, Linux: inotify），但只支持目录级监听。WatchWorkspace 在启动时递归添加所有目录，运行时动态添加新建目录。

#### 4.1.2 三层过滤机制

文件事件在被发送给 LSP 服务器前经过三层过滤：

**第一层：排除规则（shouldExcludeDir / shouldExcludeFile）**

硬编码的排除列表覆盖了常见的噪声源：

| 类别 | 排除项 |
|------|--------|
| 版本控制 | `.git` |
| 依赖目录 | `node_modules`, `vendor` |
| 构建输出 | `dist`, `build`, `out`, `bin`, `target` |
| IDE 配置 | `.idea`, `.vscode`, `.cache` |
| 二进制文件 | `.png`, `.jpg`, `.zip`, `.wasm` 等 |
| 临时文件 | `.swp`, `.tmp`, `.bak`, `~` 后缀 |
| 大文件 | 超过 5MB 的任何文件 |

这个列表目前不可配置（代码中有 `TODO: make configurable` 注释）。

**第二层：GlobPattern 注册匹配（isPathWatched）**

LSP 服务器通过 `client/registerCapability` 动态注册它关心的文件模式。例如 gopls 会注册 `**/*.go`，TypeScript 服务器注册 `**/*.{ts,js,tsx,jsx}`。

```go
func (w *WorkspaceWatcher) isPathWatched(path string) (bool, protocol.WatchKind) {
    if len(w.registrations) == 0 {
        // 无注册则监听一切
        return true, WatchChange | WatchCreate | WatchDelete
    }
    for _, reg := range w.registrations {
        if w.matchesPattern(path, reg.GlobPattern) {
            return true, *reg.Kind
        }
    }
    return false, 0
}
```

当服务器未注册任何模式时，默认监听所有文件的所有事件类型。这是一种**宽松默认策略**——宁可多通知，不要漏通知。

**第三层：防抖（debounceHandleFileEvent）**

```go
func (w *WorkspaceWatcher) debounceHandleFileEvent(ctx context.Context, uri string, changeType protocol.FileChangeType) {
    key := fmt.Sprintf("%s:%d", uri, changeType)  // URI+类型组合键
    if timer, exists := w.debounceMap[key]; exists {
        timer.Stop()  // 取消旧计时器
    }
    w.debounceMap[key] = time.AfterFunc(300*time.Millisecond, func() {
        w.handleFileEvent(ctx, uri, changeType)
    })
}
```

300ms 防抖窗口。同一文件同一类型的事件在 300ms 内只处理最后一次。这对 "保存触发多次 write 事件" 的场景尤其重要。

#### 4.1.3 事件分发策略

Write 和 Create 事件走防抖路径，Delete 和 Rename 走即时路径。这是合理的——文件删除需要立即通知 LSP 服务器（否则服务器会缓存过时的文件状态），而写入和创建可以容忍短暂延迟。

```mermaid
graph TD
    Event[文件系统事件] --> Type{事件类型}
    Type -->|Write| WatchKind1{WatchChange?}
    Type -->|Create| IsDir{是目录?}
    Type -->|Delete| WatchKind2{WatchDelete?}
    Type -->|Rename| WatchKind3{WatchDelete + WatchCreate?}

    WatchKind1 -->|是| Debounce[防抖 300ms]
    IsDir -->|是| AddWatcher[添加到 fsnotify]
    IsDir -->|否| OpenFile[打开文件]
    OpenFile --> WatchKind1b{WatchCreate?}
    WatchKind1b -->|是| Debounce
    WatchKind2 -->|是| Immediate[即时处理]
    WatchKind3 -->|先 Delete| Immediate
    WatchKind3 -->|后 Create| Debounce

    Debounce --> NotifyLSP[发送 didChangeWatchedFiles]
    Immediate --> NotifyLSP
```

对于已打开文件的 Write 事件，Watcher 使用 `didChange`（带版本号递增）代替 `didChangeWatchedFiles`。这保持了 LSP 文档同步协议的正确性。

### 4.2 语言识别系统

#### 4.2.1 DetectLanguageID 函数

`language.go` 提供了一个纯函数，通过文件扩展名映射到 LSP 规范定义的 LanguageKind 常量：

```go
func DetectLanguageID(uri string) protocol.LanguageKind {
    ext := strings.ToLower(filepath.Ext(uri))
    switch ext {
    case ".go":    return protocol.LangGo
    case ".ts":    return protocol.LangTypeScript
    case ".py":    return protocol.LangPython
    // ... 约 40 种语言
    default:       return protocol.LanguageKind("")
    }
}
```

覆盖范围从主流语言到小众语言（`.abap`、`.pug`、`.shader`），但缺少对特殊文件名的处理（如 `Makefile` 没有扩展名，`Dockerfile` 同理）。函数名为 `Detect` 有点误导——它不做检测，只做静态映射。

#### 4.2.2 服务器类型识别

Watcher 和 Client 都有独立的服务器类型识别逻辑，基于命令路径的字符串包含匹配：

```go
// watcher 中的识别
func getServerNameFromContext(ctx context.Context) string {
    if serverName, ok := ctx.Value("serverName").(string); ok { return serverName }
    // 回退到命令路径匹配
    path := strings.ToLower(w.client.Cmd.Path)
    if strings.Contains(path, "gopls") { return "gopls" }
    if strings.Contains(path, "typescript") { return "typescript" }
    // ...
}

// client 中的识别
func (c *Client) detectServerType() ServerType {
    cmdPath := strings.ToLower(c.Cmd.Path)
    if strings.Contains(cmdPath, "gopls") { return ServerTypeGo }
    // ...
}
```

两处逻辑实质相同但使用了不同的枚举值（字符串 vs int 常量），存在维护负担。

### 4.3 LSP 与工具的集成

#### 4.3.1 集成模式概览

LSP 客户端池（`map[string]*lsp.Client`）被注入到 View、Edit、Diagnostics 三个工具中。每个工具以不同方式消费 LSP 能力：

| 工具 | LSP 调用 | 时机 | 目的 |
|------|---------|------|------|
| View | `OpenFile` + `getDiagnostics` | 文件被查看时 | 打开文件 + 附带当前诊断 |
| Edit | `waitForLspDiagnostics` + `getDiagnostics` | 编辑完成后 | 等待新诊断并反馈 |
| Diagnostics | `OpenFile` + `waitForLspDiagnostics` + `getDiagnostics` | 主动调用时 | 强制刷新诊断 |

#### 4.3.2 View 工具的 LSP 集成

View 工具在读取文件后，调用 `notifyLspOpenFile` 打开文件，然后附带诊断信息返回给 AI：

```go
func (v *viewTool) Run(ctx context.Context, call ToolCall) (ToolResponse, error) {
    // ... 读取文件内容 ...
    notifyLspOpenFile(ctx, filePath, v.lspClients)
    output += getDiagnostics(filePath, v.lspClients)
    // ...
}
```

注意 View 不等待新诊断——它只读取当前缓存中的诊断。这意味着首次查看文件时可能没有诊断信息（LSP 服务器还没来得及分析）。这是一种**乐观策略**——快速返回，不阻塞用户。

#### 4.3.3 Edit 工具的 LSP 集成

Edit 工具在写入文件后，主动等待诊断更新：

```go
func (e *editTool) Run(ctx context.Context, call ToolCall) (ToolResponse, error) {
    // ... 执行编辑 ...
    if response.IsError { return response, nil }  // 编辑失败则跳过诊断

    waitForLspDiagnostics(ctx, params.FilePath, e.lspClients)
    text := fmt.Sprintf("<result>\n%s\n</result>\n", response.Content)
    text += getDiagnostics(params.FilePath, e.lspClients)
    response.Content = text
    return response, nil
}
```

编辑失败时跳过诊断等待——一个明显的优化，避免了对无效文件的 LSP 请求。

#### 4.3.4 waitForLspDiagnostics 机制

这是 LSP 工具集成中最精巧的部分：

```go
func waitForLspDiagnostics(ctx context.Context, filePath string, lsps map[string]*lsp.Client) {
    diagChan := make(chan struct{}, 1)

    for _, client := range lsps {
        originalDiags := client.GetDiagnostics()  // 快照

        handler := func(params json.RawMessage) {
            lsp.HandleDiagnostics(client, params)  // 更新缓存
            if hasDiagnosticsChanged(client.GetDiagnostics(), originalDiags) {
                diagChan <- struct{}{}  // 通知变化
            }
        }

        client.RegisterNotificationHandler("textDocument/publishDiagnostics", handler)

        // 触发重新诊断
        if client.IsFileOpen(filePath) {
            client.NotifyChange(ctx, filePath)  // 已打开：发 didChange
        } else {
            client.OpenFile(ctx, filePath)      // 未打开：发 didOpen
        }
    }

    select {
    case <-diagChan:                 // 诊断变化
    case <-time.After(5 * time.Second):  // 超时
    case <-ctx.Done():               // 上下文取消
    }
}
```

工作原理：

1. 对每个 LSP 客户端拍一个诊断快照
2. 注册临时 handler 监听 `publishDiagnostics`
3. 通过 `NotifyChange` 或 `OpenFile` 触发服务器重新分析
4. 等待诊断变化、5 秒超时或上下文取消

**已知问题**：临时 handler 会覆盖 `InitializeLSPClient` 注册的永久 handler（`RegisterNotificationHandler` 是简单 map 赋值），后续诊断推送可能不再写入缓存。

#### 4.3.5 诊断信息格式化

`getDiagnostics` 将缓存中的诊断按文件级和项目级分组，格式化为结构化文本：

```text
Error: path/to/file.go:10:5 [compiler] undefined: foo
Warn: path/to/file.go:12:1 [lint] unused variable

<diagnostic_summary>
Current file: 1 errors, 1 warnings
Project: 3 errors, 2 warnings
</diagnostic_summary>
```

每组最多 10 条，按 Error > Warn > Info > Hint 排序。这种截断策略避免了诊断信息过多导致 token 爆炸。

### 4.4 智能预加载系统

#### 4.4.1 预加载决策

Watcher 在注册文件监控模式时，会根据服务器类型决定是否预加载文件：

```go
if shouldPreloadFiles(serverName) || !hasFileWatchers {
    go func() {
        // 先开高优先级文件
        // 再遍历工作区开其余文件
    }()
}
```

预加载的触发条件：
- 服务器类型是 TypeScript 或 Java（`shouldPreloadFiles` 返回 true）
- 服务器没有注册任何文件监控模式（`!hasFileWatchers`）

第二个条件很聪明——如果服务器连文件监控都不注册，说明它可能依赖文件打开来获取信息，此时预加载是必要的。

#### 4.4.2 高优先级文件策略

每种服务器类型有各自的高优先级文件列表：

| 服务器 | 高优先级文件 |
|--------|------------|
| TypeScript | `tsconfig.json`, `package.json`, `index.ts/js`, `main.ts/js` |
| Go | `go.mod`, `go.sum`, `main.go` |
| Rust | `Cargo.toml`, `Cargo.lock`, `src/lib.rs`, `src/main.rs` |
| Python | `pyproject.toml`, `setup.py`, `requirements.txt`, `__init__.py` |
| clangd | `CMakeLists.txt`, `Makefile`, `compile_commands.json` |
| Java | `pom.xml`, `build.gradle`, 所有 `.java` 文件 |

这些文件对各自语言服务器至关重要——它们包含项目模型、依赖关系、入口点信息。没有这些文件，LSP 服务器无法正确理解项目结构。

#### 4.4.3 文件数量控制

预加载有严格的上限，防止打开过多文件压垮服务器：

| 服务器类型 | 最大预加载数 |
|-----------|------------|
| 默认 | 50 |
| TypeScript | 100 |
| Java | 200 |

每打开 10 个文件后暂停 50ms，给服务器喘息时间。预加载只打开匹配当前语言扩展名的源文件（如 TypeScript 只开 `.ts/.js/.tsx/.jsx`）。

### 4.5 工作区编辑工具函数

`util/edit.go` 实现了 `ApplyWorkspaceEdit`，将 LSP 服务器的编辑请求应用到文件系统。这是 `workspace/applyEdit` 服务端请求的底层实现。

核心算法：

1. **重叠检测**：多个编辑之间检查是否重叠，重叠则报错
2. **倒序应用**：按起始位置从后往前排序，保证后续编辑不影响前序位置
3. **行尾保持**：自动检测文件的换行风格（`\r\n` 或 `\n`），应用后保持一致
4. **多操作支持**：TextDocumentEdit、CreateFile、RenameFile、DeleteFile

## 5. 设计精妙之处与局限

### 5.1 精妙之处

**三层过滤架构**：排除规则 -> 模式匹配 -> 防抖，每层解决不同维度的噪声问题。这种分层设计使得每一层都简单、可独立测试。

**宽松默认策略**：无服务器注册时监听一切，有注册时精确过滤。确保了即使服务器不注册监控模式，系统也能工作。

**预加载的条件触发**：不只看服务器类型，还看是否有文件监控注册。这覆盖了"服务器太简单没有注册任何能力"的边缘场景。

**Edit 工具的诊断闭环**：编辑 -> 等待诊断 -> 反馈。AI 修改代码后能立即看到编译错误，形成类似人类程序员的"保存-查看-修复"循环。

**诊断截断**：每组最多 10 条，避免 token 爆炸。这在 AI 工具场景下是必要的权衡。

### 5.2 局限

**排除规则不可配置**：硬编码的排除列表无法通过配置文件修改。用户可能需要监控某些被排除的目录（如 `build/` 中的生成代码）。

**通知 handler 被覆盖**：`waitForLspDiagnostics` 的临时 handler 会永久覆盖初始化时的 handler。这是一个正确性 bug——后续的 `publishDiagnostics` 推送可能不会更新缓存。

**GlobPattern 匹配的自实现**：`matchesGlob` 和 `matchesSimpleGlob` 是手工实现的 glob 匹配，逻辑复杂且未覆盖所有 glob 语法（如 `?`、`[...]` 字符类）。虽然导入了 `doublestar` 库（用于高优先级文件匹配），但 watcher 的模式匹配没有使用它。

**语言识别的双轨制**：Watcher 和 Client 各有一套服务器类型识别逻辑，使用不同的枚举值，增加了维护成本。

**预加载的阻塞性**：预加载在 goroutine 中执行，但 `OpenFile` 是同步调用。如果 LSP 服务器启动缓慢，预加载会积压大量未完成的请求。

---

*文档生成日期：2026-04-11*
*分析基于 OpenCode 源码 internal/lsp/watcher/watcher.go + language.go + util/edit.go + client.go + internal/llm/tools/ 中的 view.go / diagnostics.go / edit.go*
