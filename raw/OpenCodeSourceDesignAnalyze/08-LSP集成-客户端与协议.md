# 08-LSP集成-客户端与协议

> 对 OpenCode 项目中 LSP 客户端实现、JSON-RPC 传输层、协议定义的深度源码分析

---

## 1. LSP 客户端架构

### 1.1 Client 结构体设计

Client 结构体是整个 LSP 集成的核心，承载了与语言服务器通信所需的全部状态。

```go
type Client struct {
    Cmd    *exec.Cmd
    stdin  io.WriteCloser
    stdout *bufio.Reader
    stderr io.ReadCloser

    nextID atomic.Int32

    handlers   map[int32]chan *Message
    handlersMu sync.RWMutex

    serverRequestHandlers map[string]ServerRequestHandler
    serverHandlersMu      sync.RWMutex

    notificationHandlers map[string]NotificationHandler
    notificationMu       sync.RWMutex

    diagnostics   map[protocol.DocumentUri][]protocol.Diagnostic
    diagnosticsMu sync.RWMutex

    openFiles   map[string]*OpenFileInfo
    openFilesMu sync.RWMutex

    serverState atomic.Value
}
```

按职责分组，这些字段可以划分为五个子系统：

| 子系统 | 字段 | 锁类型 | 职责 |
|--------|------|--------|------|
| 进程管理 | `Cmd`, `stdin`, `stdout`, `stderr` | 无 | 管理 LSP 子进程的 I/O 管道 |
| 请求调度 | `nextID`, `handlers` | `RWMutex` | 分配请求 ID，将响应路由到等待方 |
| 反向请求 | `serverRequestHandlers` | `RWMutex` | 处理服务器主动发起的请求 |
| 通知处理 | `notificationHandlers` | `RWMutex` | 处理服务器推送的通知 |
| 状态缓存 | `diagnostics`, `openFiles`, `serverState` | 各自独立锁 | 本地缓存诊断信息、文件状态、服务器状态 |

**设计特点**：每个子系统使用独立的锁，而非一把大锁。这降低了锁竞争——文件同步操作不会阻塞通知处理，诊断读取不会阻塞请求调度。

### 1.2 进程启动

`NewClient` 函数负责创建 LSP 子进程并初始化通信管道。

```go
func NewClient(ctx context.Context, command string, args ...string) (*Client, error) {
    cmd := exec.CommandContext(ctx, command, args...)
    cmd.Env = os.Environ()

    stdin, _ := cmd.StdinPipe()
    stdout, _ := cmd.StdoutPipe()
    stderr, _ := cmd.StderrPipe()

    client := &Client{...}
    client.serverState.Store(StateStarting)

    cmd.Start()

    // stderr 独立 goroutine 转发
    go func() {
        scanner := bufio.NewScanner(stderr)
        for scanner.Scan() {
            fmt.Fprintf(os.Stderr, "LSP Server: %s\n", scanner.Text())
        }
    }()

    // 消息处理主循环
    go func() {
        defer logging.RecoverPanic("LSP-message-handler", func() {
            logging.ErrorPersist("LSP message handler crashed")
        })
        client.handleMessages()
    }()

    return client, nil
}
```

三个关键设计决策：

1. **继承环境变量**：`cmd.Env = os.Environ()` 确保 LSP 服务器（如 gopls）能找到 Go 工具链等依赖
2. **stderr 转发**：不丢弃 stderr 输出，而是转发到 OpenCode 自身的 stderr，便于调试
3. **panic 恢复**：消息处理主循环用 `RecoverPanic` 包裹，崩溃时记录错误但不影响其他组件

## 2. JSON-RPC 传输层

### 2.1 消息格式

LSP 使用 JSON-RPC 2.0 协议，传输格式为 `Content-Length` 头 + JSON 正文。

`Message` 结构体统一表示请求、响应和通知三种消息类型：

```go
type Message struct {
    JSONRPC string          `json:"jsonrpc"`
    ID      int32           `json:"id,omitempty"`
    Method  string          `json:"method,omitempty"`
    Params  json.RawMessage `json:"params,omitempty"`
    Result  json.RawMessage `json:"result,omitempty"`
    Error   *ResponseError  `json:"error,omitempty"`
}
```

通过字段组合区分消息类型：

| 消息类型 | ID | Method | Params | Result/Error |
|---------|-----|--------|--------|-------------|
| 客户端请求 | 非零 | 非空 | 有 | - |
| 服务端响应 | 非零 | 空 | - | 有其一 |
| 通知 | 零 | 非空 | 有 | - |
| 服务端请求 | 非零 | 非空 | 有 | - |

**注意**：服务端请求和客户端请求的字段模式完全相同（都有 ID 和 Method）。`handleMessages` 中的路由逻辑是：先检查 `Method != "" && ID != 0`（服务端请求），再检查 `Method != "" && ID == 0`（通知），最后检查 `ID != 0 && Method == ""`（响应）。路由优先级决定了消息归属。

### 2.2 消息写入

```go
func WriteMessage(w io.Writer, msg *Message) error {
    data, _ := json.Marshal(msg)
    fmt.Fprintf(w, "Content-Length: %d\r\n\r\n", len(data))
    w.Write(data)
    return nil
}
```

遵循 LSP 规范的 Base Protocol：`Content-Length` 头 + `\r\n\r\n` 分隔 + UTF-8 正文。

### 2.3 消息读取

```go
func ReadMessage(r *bufio.Reader) (*Message, error) {
    var contentLength int
    for {
        line, _ := r.ReadString('\n')
        line = strings.TrimSpace(line)
        if line == "" { break }
        if strings.HasPrefix(line, "Content-Length: ") {
            fmt.Sscanf(line, "Content-Length: %d", &contentLength)
        }
    }
    content := make([]byte, contentLength)
    io.ReadFull(r, content)
    var msg Message
    json.Unmarshal(content, &msg)
    return &msg, nil
}
```

逐行读取 header 直到空行，然后按 `Content-Length` 精确读取正文。忽略除 `Content-Length` 外的其他 header（如 `Content-Type`），因为 LSP 规范要求只使用 `Content-Length`。

### 2.4 消息分发

`handleMessages` 是消息处理的主循环，运行在独立 goroutine 中：

```mermaid
graph TD
    ReadMsg[ReadMessage 从 stdout 读取]
    ReadMsg --> Check{消息类型判断}
    Check -->|Method 非空 且 ID 非零| ServerReq[服务端请求处理]
    Check -->|Method 非空 且 ID 为零| Notify[通知处理]
    Check -->|ID 非零 且 Method 为空| Response[响应路由]
    ServerReq --> LookupHandler[查找 serverRequestHandlers]
    LookupHandler -->|找到| CallHandler[调用 handler 返回结果]
    LookupHandler -->|未找到| MethodNotFound[返回 -32601 错误]
    CallHandler --> WriteResp[WriteMessage 写回响应]
    MethodNotFound --> WriteResp
    Notify --> LookupNotify[查找 notificationHandlers]
    LookupNotify -->|找到| GoHandler[go handler 异步执行]
    LookupNotify -->|未找到| SkipNotify[忽略]
    Response --> LookupChan[查找 handlers 映射]
    LookupChan -->|找到| SendChan[ch <- msg 并 close]
    LookupChan -->|未找到| SkipResp[忽略]
```

**关键设计**：

- 服务端请求是同步处理的——必须发送响应后才能继续读取下一条消息
- 通知是异步处理的——`go handler(msg.Params)`，不阻塞主循环
- 响应通过 channel 传递给等待的调用方，然后关闭 channel

## 3. 请求 ID 管理

### 3.1 原子计数器

```go
nextID atomic.Int32
```

使用 `atomic.Int32` 生成单调递增的请求 ID。在 `Call` 方法中：

```go
id := c.nextID.Add(1)
```

原子操作保证并发安全——即使多个 goroutine 同时发起请求，ID 也不会重复。

**为何用 `int32` 而非 `int64`**：JSON-RPC 规范未限制 ID 类型的范围。`int32` 提供 21 亿次不重复的 ID，对 LSP 客户端场景完全足够。使用更小的类型也减少了 JSON 序列化的开销。

### 3.2 Handler 映射机制

```go
// 注册
ch := make(chan *Message, 1)
c.handlersMu.Lock()
c.handlers[id] = ch
c.handlersMu.Unlock()

// 清理
defer func() {
    c.handlersMu.Lock()
    delete(c.handlers, id)
    c.handlersMu.Unlock()
}()

// 发送请求
WriteMessage(c.stdin, msg)

// 阻塞等待
resp := <-ch
```

这是一个典型的 **Future/Promise** 模式：

1. 创建带缓冲（容量 1）的 channel 作为一次性信箱
2. 将信箱注册到 `handlers` 映射
3. 发送请求后阻塞在 channel 上
4. `handleMessages` 循环收到响应后，查找映射、发送到 channel、关闭 channel
5. `defer` 确保无论成功或失败都清理映射条目

**缓冲大小 1 的意义**：`handleMessages` 发送响应时不会阻塞。即使调用方因超时不再等待，响应仍能写入 channel，不会卡住消息循环。

### 3.3 潜在问题

`Call` 方法没有 context 取消机制——`resp := <-ch` 是无限期阻塞。如果服务器永远不响应，这个 goroutine 会泄漏。目前代码中 `WaitForServerReady` 使用了带超时的 context，但 `Call` 本身并不检查 context。

## 4. LSP 生命周期

### 4.1 完整生命周期

```mermaid
stateDiagram-v2
    [*] --> Creating: NewClient
    Creating --> Starting: cmd.Start
    Starting --> Initializing: InitializeLSPClient
    Initializing --> WaitingReady: WaitForServerReady
    WaitingReady --> Ready: ping 成功
    WaitingReady --> Error: 30s 超时
    Ready --> Active: 注册 watcher
    Active --> Active: 正常工作
    Active --> Restarting: panic 恢复
    Restarting --> Creating: 重新创建
    Ready --> ShuttingDown: App.Shutdown
    ShuttingDown --> [*]: Close
```

### 4.2 初始化阶段

`InitializeLSPClient` 执行两步握手：

```go
// 第一步：发送 initialize 请求
c.Call(ctx, "initialize", initParams, &result)

// 第二步：发送 initialized 通知
c.Notify(ctx, "initialized", struct{}{})

// 注册反向请求和通知处理器
c.RegisterServerRequestHandler("workspace/applyEdit", HandleApplyEdit)
c.RegisterServerRequestHandler("workspace/configuration", HandleWorkspaceConfiguration)
c.RegisterServerRequestHandler("client/registerCapability", HandleRegisterCapability)
c.RegisterNotificationHandler("window/showMessage", HandleServerMessage)
c.RegisterNotificationHandler("textDocument/publishDiagnostics", func(params json.RawMessage) {
    HandleDiagnostics(c, params)
})

// 第三步：发送 Initialized 通知（LSP 规范要求）
c.Initialized(ctx, protocol.InitializedParams{})
```

初始化参数中声明了客户端能力，告诉服务器支持哪些功能：

- `workspace.configuration: true` — 支持配置拉取
- `workspace.didChangeWatchedFiles.dynamicRegistration: true` — 支持动态注册文件监控
- `textDocument.synchronization.didSave: true` — 支持保存通知
- `textDocument.publishDiagnostics.versionSupport: true` — 诊断支持版本号

### 4.3 就绪检测

`WaitForServerReady` 使用轮询策略，每 500ms 发送一次探测请求，最多等待 30s：

```go
ticker := time.NewTicker(500 * time.Millisecond)
for {
    select {
    case <-ctx.Done():
        c.SetServerState(StateError)
    case <-ticker.C:
        err := c.pingServerByType(ctx, serverType)
        if err == nil {
            c.SetServerState(StateReady)
            return nil
        }
    }
}
```

探测策略根据服务器类型差异化：

| 服务器类型 | 探测方法 |
|-----------|---------|
| TypeScript | 先尝试 `workspace/symbol`，再尝试对已打开文件发 `textDocument/documentSymbol`，最后回退到 `$/cancelRequest` |
| Go / Rust | `workspace/symbol` |
| 其他 | `workspace/symbol`，回退到 `$/cancelRequest` |

TypeScript 服务器的特殊处理：它需要先打开一些关键配置文件和源文件，服务器才能正常响应请求。`openKeyConfigFiles` 会自动打开 `tsconfig.json`、`package.json` 等文件。

### 4.4 优雅关闭

关闭流程是两阶段的：

```go
func (c *Client) Close() error {
    ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
    defer cancel()
    c.CloseAllFiles(ctx)     // 先关闭所有已打开文件
    c.stdin.Close()          // 关闭 stdin 通知服务器

    done := make(chan error, 1)
    go func() { done <- c.Cmd.Wait() }()

    select {
    case err := <-done:
        return err
    case <-time.After(2 * time.Second):
        c.Cmd.Process.Kill()  // 超时则强制杀进程
        return fmt.Errorf("process killed after timeout")
    }
}
```

先用 5 秒超时关闭所有文件（发送 `textDocument/didClose`），然后关闭 stdin。等待进程退出最多 2 秒，超时则 `Kill`。这种"先礼后兵"的策略确保了正常情况下的优雅退出，异常情况下也不会无限等待。

## 5. 核心方法封装

### 5.1 方法生成

`methods.go` 是自动生成的，包含了 LSP 3.17 规范定义的所有方法。每个方法都是对 `Call` 或 `Notify` 的薄封装：

```go
// 请求方法 - 使用 Call
func (c *Client) Hover(ctx context.Context, params protocol.HoverParams) (protocol.Hover, error) {
    var result protocol.Hover
    err := c.Call(ctx, "textDocument/hover", params, &result)
    return result, err
}

// 通知方法 - 使用 Notify
func (c *Client) DidOpen(ctx context.Context, params protocol.DidOpenTextDocumentParams) error {
    return c.Notify(ctx, "textDocument/didOpen", params)
}
```

### 5.2 方法覆盖范围

自动生成的方法覆盖了 LSP 3.17 的全部能力。按功能分组：

**文档操作**：`DidOpen`、`DidChange`、`DidClose`、`DidSave`、`WillSave`

**代码导航**：`Definition`、`Declaration`、`Implementation`、`TypeDefinition`、`References`、`DocumentHighlight`、`Hover`、`Completion`

**符号**：`DocumentSymbol`、`Symbol`（workspace/symbol）

**代码操作**：`CodeAction`、`Rename`、`CodeLens`、`Formatting`、`RangeFormatting`

**诊断**：`Diagnostic`、`DiagnosticWorkspace`

**语义化**：`SemanticTokensFull`、`SemanticTokensFullDelta`、`SemanticTokensRange`

**文件操作**：`DidCreateFiles`、`DidRenameFiles`、`DidDeleteFiles`、`WillCreateFiles`、`WillRenameFiles`、`WillDeleteFiles`

**调用/类型层次**：`PrepareCallHierarchy`、`IncomingCalls`、`OutgoingCalls`、`PrepareTypeHierarchy`、`Supertypes`、`Subtypes`

虽然方法定义齐全，但运行时实际被调用的方法很有限。AI 工具层面只直接使用了 diagnostics，文件同步方法由 watcher 间接调用。

## 6. 诊断信息管理

### 6.1 推送式诊断

LSP 诊断信息通过服务器推送的方式到达客户端。服务器主动发送 `textDocument/publishDiagnostics` 通知，客户端缓存到本地：

```go
func HandleDiagnostics(client *Client, params json.RawMessage) {
    var diagParams protocol.PublishDiagnosticsParams
    json.Unmarshal(params, &diagParams)

    client.diagnosticsMu.Lock()
    defer client.diagnosticsMu.Unlock()

    client.diagnostics[diagParams.URI] = diagParams.Diagnostics
}
```

缓存策略是**全量替换**——每次收到同一 URI 的诊断时，完全替换之前的缓存。这符合 LSP 规范：每次 `publishDiagnostics` 通知代表该文件的完整诊断集合，不是增量。

### 6.2 拉取式诊断

客户端也可以主动请求诊断：

```go
func (c *Client) Diagnostic(ctx context.Context, params protocol.DocumentDiagnosticParams) (protocol.DocumentDiagnosticReport, error) {
    var result protocol.DocumentDiagnosticReport
    err := c.Call(ctx, "textDocument/diagnostic", params, &result)
    return result, err
}
```

但在 OpenCode 的实际代码中，`Diagnostic` 方法只在 `methods.go` 中定义，未被任何工具或 watcher 调用。所有诊断信息都依赖推送模式。

### 6.3 AI 工具中的诊断获取

`diagnostics.go` 工具实现了一个主动触发的诊断获取流程：

```go
func (b *diagnosticsTool) Run(ctx context.Context, call ToolCall) (ToolResponse, error) {
    if params.FilePath != "" {
        notifyLspOpenFile(ctx, params.FilePath, lsps)      // 确保文件已打开
        waitForLspDiagnostics(ctx, params.FilePath, lsps)   // 等待诊断推送
    }
    output := getDiagnostics(params.FilePath, lsps)         // 读取缓存
    return NewTextResponse(output), nil
}
```

`waitForLspDiagnostics` 的实现比较精妙——它临时注册一个新的 `publishDiagnostics` handler，等待诊断变化或超时（5 秒）：

```go
func waitForLspDiagnostics(ctx context.Context, filePath string, lsps map[string]*lsp.Client) {
    diagChan := make(chan struct{}, 1)
    for _, client := range lsps {
        // 备份当前诊断快照
        originalDiags := make(map[protocol.DocumentUri][]protocol.Diagnostic)
        maps.Copy(originalDiags, client.GetDiagnostics())

        handler := func(params json.RawMessage) {
            lsp.HandleDiagnostics(client, params)
            if hasDiagnosticsChanged(client.GetDiagnostics(), originalDiags) {
                select {
                case diagChan <- struct{}{}:
                default:
                }
            }
        }

        client.RegisterNotificationHandler("textDocument/publishDiagnostics", handler)
        // 触发文件变更以强制服务器重新诊断
        if client.IsFileOpen(filePath) {
            client.NotifyChange(ctx, filePath)
        } else {
            client.OpenFile(ctx, filePath)
        }
    }

    select {
    case <-diagChan:
    case <-time.After(5 * time.Second):
    case <-ctx.Done():
    }
}
```

**问题**：这里覆盖了 `InitializeLSPClient` 注册的原始 handler。由于 `RegisterNotificationHandler` 是简单的 map 赋值，调用 `waitForLspDiagnostics` 后原始 handler 会被永久替换，后续诊断推送不再通过 `HandleDiagnostics` 写入缓存。

### 6.4 诊断展示

`getDiagnostics` 函数将缓存中的诊断格式化为人类可读的文本输出。按文件和项目分组，每组最多显示 10 条，按严重程度（Error > Warn > Info > Hint）排序：

```text
Error: path/to/file.go:10:5 [compiler][ Undefined] undefined: foo
Warn: path/to/file.go:12:1 [lint] unused variable

<diagnostic_summary>
Current file: 1 errors, 1 warnings
Project: 3 errors, 2 warnings
</diagnostic_summary>
```

## 7. 文件同步

### 7.1 文件生命周期

Client 维护 `openFiles` 映射跟踪已打开的文件及其版本号：

```go
type OpenFileInfo struct {
    Version int32
    URI     protocol.DocumentUri
}
```

文件同步遵循 LSP 的文档同步协议：

```mermaid
graph LR
    Open[OpenFile<br/>didOpen] --> Active[已打开状态]
    Active --> Change[NotifyChange<br/>didChange]
    Change --> Active
    Active --> Close[CloseFile<br/>didClose]
    Close --> Closed[已关闭状态]
    Closed --> Open
```

### 7.2 OpenFile

```go
func (c *Client) OpenFile(ctx context.Context, filepath string) error {
    uri := fmt.Sprintf("file://%s", filepath)
    // 幂等检查：已打开则跳过
    if _, exists := c.openFiles[uri]; exists { return nil }
    content, _ := os.ReadFile(filepath)
    c.Notify(ctx, "textDocument/didOpen", DidOpenTextDocumentParams{
        TextDocument: TextDocumentItem{
            URI: uri, LanguageID: DetectLanguageID(uri), Version: 1, Text: string(content),
        },
    })
    c.openFiles[uri] = &OpenFileInfo{Version: 1, URI: uri}
    return nil
}
```

两个设计要点：

1. **幂等性**：重复打开同一文件不会重复发送 `didOpen` 通知
2. **全量同步**：每次打开文件都读取完整内容发送给服务器，使用增量同步模式中的"全量更新"子模式（LSP 支持增量和全量两种同步模式，这里选择了全量）

### 7.3 NotifyChange

```go
func (c *Client) NotifyChange(ctx context.Context, filepath string) error {
    content, _ := os.ReadFile(filepath)
    fileInfo.Version++
    version := fileInfo.Version
    c.Notify(ctx, "textDocument/didChange", DidChangeTextDocumentParams{
        TextDocument: VersionedTextDocumentIdentifier{Version: version},
        ContentChanges: []TextDocumentContentChangeEvent{
            {Value: TextDocumentContentChangeWholeDocument{Text: string(content)}},
        },
    })
    return nil
}
```

每次变更版本号自增，并发送完整文件内容。这是 LSP 全量同步模式的标准做法——服务器不需要自己维护文档状态，每次都拿到最新完整内容。

**未打开文件的处理**：`NotifyChange` 要求文件必须在 `openFiles` 中，否则返回错误。这是一个保守策略——不允许对未打开的文件发送变更通知。

### 7.4 CloseFile 与 CloseAllFiles

关闭文件时从 `openFiles` 映射中删除条目。`CloseAllFiles` 先收集所有 URI，再逐个关闭，避免了在持锁期间发起网络请求的死锁风险。

## 8. 多语言支持

### 8.1 语言识别

`language.go` 中的 `DetectLanguageID` 函数通过文件扩展名映射到 LSP 的 `LanguageKind` 常量。覆盖了约 40 种文件类型，从主流语言（`.go`、`.py`、`.rs`）到小众语言（`.abap`、`.pug`、`.shader`）。

这个映射表是静态的，不支持自定义扩展名到语言的映射。如果用户使用了非标准扩展名（如 `.tsx` 用 `.jsx` 扩展名），可能无法正确识别。

### 8.2 服务器类型检测

Client 内部有服务器类型检测机制，基于命令路径字符串匹配：

```go
func (c *Client) detectServerType() ServerType {
    cmdPath := strings.ToLower(c.Cmd.Path)
    switch {
    case strings.Contains(cmdPath, "gopls"):           return ServerTypeGo
    case strings.Contains(cmdPath, "typescript"):       return ServerTypeTypeScript
    case strings.Contains(cmdPath, "rust-analyzer"):    return ServerTypeRust
    case strings.Contains(cmdPath, "pyright"):          return ServerTypePython
    default:                                            return ServerTypeGeneric
    }
}
```

`contains` 匹配而非精确匹配，目的是兼容不同安装路径（如 `/usr/local/bin/gopls`、`/home/user/.local/bin/gopls`）。

### 8.3 服务器发现与启动

OpenCode 采用**配置驱动**的方式——用户在 `config.yaml` 中显式声明要启动哪些 LSP 服务器：

```yaml
lsp:
  go:
    command: gopls
    args: []
  typescript:
    command: typescript-language-server
    args: ["--stdio"]
```

没有自动发现机制。如果用户没有配置 LSP 服务器，`cfg.LSP` 为空 map，不会启动任何 LSP 服务。

## 9. 客户端池管理

### 9.1 App 中的 LSP 集成

App 结构体管理 LSP 客户端池：

```go
type App struct {
    LSPClients         map[string]*lsp.Client
    clientsMutex       sync.RWMutex
    watcherCancelFuncs []context.CancelFunc
    cancelFuncsMutex   sync.Mutex
    watcherWG          sync.WaitGroup
}
```

初始化流程在 `app.go` 的 `New` 函数中：

```go
go app.initLSPClients(ctx)  // 后台启动
```

LSP 初始化完全在后台进行，不阻塞应用启动。

### 9.2 并发初始化

```go
func (app *App) initLSPClients(ctx context.Context) {
    for name, clientConfig := range cfg.LSP {
        go app.createAndStartLSPClient(ctx, name, clientConfig.Command, clientConfig.Args...)
    }
}
```

每个 LSP 服务器在独立 goroutine 中启动。这意味着配置了 5 个 LSP 服务器时，它们并行初始化，总等待时间取决于最慢的那个，而非累加。

### 9.3 工具集成

LSP 客户端池被传递给多个 AI 工具：

```go
// tools.go
agent.CoderAgentTools(permissions, sessions, messages, history, app.LSPClients)
```

在工具层面，LSP 客户端被以下工具使用：

| 工具 | LSP 使用方式 |
|------|-------------|
| `diagnostics` | 主动获取诊断信息 |
| `view` | 打开文件时通知 LSP，附带诊断信息 |
| `edit` | 编辑后等待诊断反馈 |
| `write` | 写入后等待诊断反馈 |
| `patch` | 补丁后等待诊断反馈 |

`edit`、`write`、`patch` 工具在执行修改后都会调用 `waitForLspDiagnostics` + `getDiagnostics`，形成"修改 -> 检查 -> 反馈"的闭环。

### 9.4 优雅关闭

```go
func (app *App) Shutdown() {
    // 第一步：取消所有 watcher
    for _, cancel := range app.watcherCancelFuncs { cancel() }
    app.watcherWG.Wait()

    // 第二步：关闭所有 LSP 客户端
    clients := make(map[string]*lsp.Client)
    maps.Copy(clients, app.LSPClients)  // 复制一份避免持锁

    for name, client := range clients {
        shutdownCtx, _ := context.WithTimeout(context.Background(), 5*time.Second)
        client.Shutdown(shutdownCtx)
    }
}
```

先停 watcher 再停 client。`maps.Copy` 复制一份映射，避免在关闭过程中持锁。每个客户端关闭最多 5 秒。

### 9.5 自动恢复

当 watcher goroutine panic 时，`RecoverPanic` 会触发重启：

```go
func (app *App) runWorkspaceWatcher(ctx context.Context, name string, ...) {
    defer app.watcherWG.Done()
    defer logging.RecoverPanic("LSP-"+name, func() {
        app.restartLSPClient(ctx, name)
    })
    workspaceWatcher.WatchWorkspace(ctx, config.WorkingDirectory())
}
```

重启策略是先删后关：

```go
func (app *App) restartLSPClient(ctx context.Context, name string) {
    app.clientsMutex.Lock()
    oldClient, exists := app.LSPClients[name]
    if exists { delete(app.LSPClients, name) }  // 先从 map 删除
    app.clientsMutex.Unlock()

    if exists && oldClient != nil {
        shutdownCtx, _ := context.WithTimeout(context.Background(), 5*time.Second)
        oldClient.Shutdown(shutdownCtx)  // 再关闭旧客户端
    }

    app.createAndStartLSPClient(ctx, name, ...)  // 创建新客户端
}
```

先从 map 删除再关闭，防止其他 goroutine 在关闭过程中获取到已失效的旧客户端。

## 10. 事件处理器

### 10.1 处理器注册

在初始化阶段，Client 注册了四个处理器：

| 方法 | 类型 | 处理器 |
|------|------|--------|
| `workspace/applyEdit` | 服务端请求 | `HandleApplyEdit` |
| `workspace/configuration` | 服务端请求 | `HandleWorkspaceConfiguration` |
| `client/registerCapability` | 服务端请求 | `HandleRegisterCapability` |
| `textDocument/publishDiagnostics` | 通知 | `HandleDiagnostics` |
| `window/showMessage` | 通知 | `HandleServerMessage` |

### 10.2 HandleApplyEdit

服务器请求客户端应用工作区编辑：

```go
func HandleApplyEdit(params json.RawMessage) (any, error) {
    var edit protocol.ApplyWorkspaceEditParams
    json.Unmarshal(params, &edit)
    err := util.ApplyWorkspaceEdit(edit.Edit)
    if err != nil {
        return protocol.ApplyWorkspaceEditResult{Applied: false, FailureReason: err.Error()}, nil
    }
    return protocol.ApplyWorkspaceEditResult{Applied: true}, nil
}
```

这是"code action"类功能的基础——服务器可以通过这个请求让客户端直接修改文件。

### 10.3 HandleRegisterCapability

处理服务器动态注册能力的请求，目前只处理 `workspace/didChangeWatchedFiles`：

```go
func HandleRegisterCapability(params json.RawMessage) (any, error) {
    for _, reg := range registerParams.Registrations {
        switch reg.Method {
        case "workspace/didChangeWatchedFiles":
            notifyFileWatchRegistration(reg.ID, options.Watchers)
        }
    }
    return nil, nil
}
```

通过全局变量 `fileWatchHandler` 将 watcher 注册转发给 WorkspaceWatcher。这是一种**发布-订阅**模式——handlers.go 不直接依赖 watcher 包，而是通过函数回调解耦。

### 10.4 HandleWorkspaceConfiguration

```go
func HandleWorkspaceConfiguration(params json.RawMessage) (any, error) {
    return []map[string]any{{}}, nil
}
```

返回空配置。大多数 LSP 服务器在没有特殊配置时可以正常工作。

## 11. 协议层设计

### 11.1 文件结构

`protocol/` 目录包含了 LSP 协议的完整类型定义：

| 文件 | 来源 | 职责 |
|------|------|------|
| `tsprotocol.go` | 自动生成 | LSP 3.17 全部类型定义（278K 行） |
| `tsjson.go` | 自动生成 | JSON 序列化/反序列化辅助 |
| `interface.go` | 手写 | 工作区符号和文档符号的结果接口 |
| `tsdocument-changes.go` | 手写 | DocumentChange 联合类型的 JSON 处理 |
| `pattern_interfaces.go` | 手写 | GlobPattern 到 PatternInfo 的转换 |
| `uri.go` | 手写 | DocumentUri 与文件路径互转 |
| `tables.go` | 手写 | SymbolKind 到字符串的映射 |

### 11.2 自动生成 vs 手写

`tsprotocol.go` 和 `tsjson.go` 是从 TypeScript 类型定义自动生成的（文件头注释 "Generated code. Do not edit"）。手写的文件处理自动生成代码无法覆盖的复杂场景：

- **DocumentChange 联合类型**：LSP 规范中 DocumentChange 是一个 sum type（TextDocumentEdit | CreateFile | RenameFile | DeleteFile），需要手写 `UnmarshalJSON` 通过 `kind` 字段判断类型
- **GlobPattern 模式匹配**：字符串或 RelativePattern 的联合类型，需要手写 `AsPattern` 转换方法
- **URI 处理**：VS Code 的各种 URI 编码怪癖（双斜杠、过度转义、Windows 盘符大小写）需要手写修正逻辑

### 11.3 结果类型接口

`interface.go` 为 LSP 中常见的"多种返回类型"场景定义了统一接口：

```go
type WorkspaceSymbolResult interface {
    GetName() string
    GetLocation() Location
    isWorkspaceSymbol()
}

// WorkspaceSymbol 和 SymbolInformation 都实现了这个接口
```

这样调用方不需要关心底层是 `[]WorkspaceSymbol` 还是 `[]SymbolInformation`，统一通过接口访问。

## 12. 设计精妙之处

### 12.1 统一的 Message 结构体

用一个结构体表示请求/响应/通知三种消息类型，通过字段组合区分。避免了定义多个消息类型和对应的序列化逻辑。代价是路由逻辑稍显复杂（需要按优先级检查字段组合）。

### 12.2 原子 ID + Handler 映射

`atomic.Int32` + `map[int32]chan *Message` 是一个轻量且高效的请求-响应关联机制。无需复杂的回调链或 Promise 链，channel 天然支持阻塞等待和超时。

### 12.3 锁的细粒度拆分

`Client` 的六个子系统中，`handlers`、`serverRequestHandlers`、`notificationHandlers`、`diagnostics`、`openFiles` 各有自己的锁。这意味着发送请求不会阻塞通知处理，读取诊断不会阻塞文件操作。在高频 LSP 通信场景下，这种设计减少了不必要的锁竞争。

### 12.4 先删后关的重启策略

`restartLSPClient` 先从 map 中删除旧客户端，再执行关闭。如果关闭过程耗时或触发新操作，其他 goroutine 不会拿到已失效的引用。

### 12.5 通知处理器的异步执行

`handleMessages` 中通知处理器通过 `go handler(msg.Params)` 异步执行。这保证了消息循环不会因为某个慢通知处理器（比如大量诊断推送）而卡住。

## 13. 设计局限

### 13.1 Call 缺少超时和取消

`Call` 方法不检查 context，`resp := <-ch` 是无限期阻塞。如果服务器不响应，goroutine 永远不会释放。应该使用 `select` 同时监听 channel 和 `ctx.Done()`。

### 13.2 通知处理器被覆盖

`RegisterNotificationHandler` 是简单的 map 赋值，后注册的 handler 会覆盖先注册的。`waitForLspDiagnostics` 中临时注册的 handler 会覆盖 `InitializeLSPClient` 注册的永久 handler，导致后续诊断推送不再写入缓存。

### 13.3 无健康检查

只在初始化时做一次 `WaitForServerReady`，运行时没有心跳检测。服务器可能"假死"——进程存在但不响应请求，客户端无法感知。

### 13.4 无重启退避

`restartLSPClient` 失败后立即重试，没有指数退避。如果服务器因环境问题持续崩溃，可能陷入重启风暴。

### 13.5 全量文件同步

`NotifyChange` 每次发送完整文件内容。对于大型文件（如自动生成的代码），频繁的全量同步会带来显著的性能开销。LSP 支持增量同步模式，但 OpenCode 未使用。

### 13.6 全局 fileWatchHandler

`handlers.go` 中的 `fileWatchHandler` 是包级全局变量。如果创建多个 Client 实例，后注册的 handler 会覆盖先注册的。当前代码中每个 App 只有一组 watcher，暂未触发此问题，但这是一个潜在的正确性风险。

---

*文档生成日期：2026-04-11*
*分析基于 OpenCode 源码 internal/lsp/ 目录全部文件 + internal/app/lsp.go + internal/llm/tools/diagnostics.go*
