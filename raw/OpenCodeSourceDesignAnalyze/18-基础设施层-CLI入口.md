# 19 - 基础设施层：CLI 入口与 App 生命周期

> **项目**: OpenCode (`/Users/zhushanwen/GitApp/opencode-ai`)
> **核心源文件**:
> - `main.go` -- 程序入口，panic 恢复兜底
> - `cmd/root.go` -- Cobra 命令定义、RunE 主流程、PubSub 订阅管道
> - `cmd/schema/main.go` -- 独立工具：生成配置 JSON Schema
> - `internal/app/app.go` -- App 结构体、依赖组装、非交互模式、Shutdown
> - `internal/app/lsp.go` -- LSP 客户端初始化与崩溃重启

---

## 1. 整体架构

OpenCode 的 CLI 层采用"极简单命令"设计：只有一个根命令，通过标志区分交互模式和非交互模式。所有业务功能都在 TUI 内部的斜杠命令实现（如 `/compact`、`/model`），CLI 入口只负责启动应用。

```mermaid
graph TB
    A[main.go] -->|委托| B[cmd.Execute]
    B --> C[rootCmd.RunE]

    C --> D{help 或 version?}
    D -->|是| E[打印后退出]
    D -->|否| F[config.Load]
    F --> G[db.Connect]
    G --> H[app.New]
    H --> I[initMCPTools]

    I --> J{prompt 不为空?}
    J -->|是| K[非交互模式]
    J -->|否| L[交互模式]

    K --> M[app.RunNonInteractive]
    L --> N[tea.NewProgram TUI]
    N --> O[setupSubscriptions]
    O --> P[program.Run]
    P --> Q[cleanup + app.Shutdown]
```

---

## 2. 启动流程

### 2.1 main.go -- 极简入口

```go
func main() {
    defer logging.RecoverPanic("main", func() {
        logging.ErrorPersist("Application terminated due to unhandled panic")
    })
    cmd.Execute()
}
```

`main()` 只做两件事：
1. 注册 panic 恢复钩子 -- 即使 `Execute()` 内部发生 panic，错误信息也会被持久化到日志文件（包括完整堆栈），不会静默崩溃
2. 委托 `cmd.Execute()` 执行全部业务逻辑

`RecoverPanic` 的实现不仅调用 `recover()`，还会创建一个带时间戳的 panic 日志文件（如 `opencode-panic-main-20260411-143000.log`），写入完整堆栈信息。这保证了生产环境中的崩溃可追溯。

### 2.2 cmd.Execute -- Cobra 入口

```go
func Execute() {
    err := rootCmd.Execute()
    if err != nil {
        os.Exit(1)
    }
}
```

直接委托 Cobra 执行 rootCmd，出错则 `os.Exit(1)`。

### 2.3 init -- 标志注册

所有命令行标志在 `init()` 中注册，遵循 Cobra 的"定义与执行分离"模式：

| 标志 | 短标志 | 类型 | 默认值 | 用途 |
|------|--------|------|--------|------|
| `--help` | `-h` | bool | false | 显示帮助 |
| `--version` | `-v` | bool | false | 打印版本号 |
| `--debug` | `-d` | bool | false | 启用调试日志 |
| `--cwd` | `-c` | string | "" | 指定工作目录 |
| `--prompt` | `-p` | string | "" | 非交互模式提示词 |
| `--output-format` | `-f` | string | "text" | 输出格式 text/json |
| `--quiet` | `-q` | bool | false | 隐藏非交互模式 spinner |

`output-format` 标志注册了 Shell 自动补全函数（`RegisterFlagCompletionFunc`），用户在终端按 Tab 可补全 `text` 或 `json`。

---

## 3. RunE 主流程

rootCmd 的 `RunE` 是整个应用的核心编排函数。执行流程严格遵循依赖链：

```text
目录处理 → 配置加载 → 数据库连接 → App 组装 → MCP 初始化 → 模式分支
```

### 3.1 前置处理

```go
// 目录处理：优先使用 -c 指定的目录，否则取当前工作目录
if cwd != "" {
    os.Chdir(cwd)
} else {
    cwd = os.Getwd()
}
```

先切换目录，再加载配置。这确保 `config.Load` 在正确的项目目录下查找配置文件（如 `opencode.json`）。

### 3.2 配置加载

```go
_, err := config.Load(cwd, debug)
```

`config.Load` 使用 Viper 从多个来源加载配置：配置文件、环境变量、命令行标志。加载过程包括 LLM Provider 的 API Key 探测（检查 Anthropic、OpenAI 等环境变量是否已设置）。

### 3.3 数据库连接

```go
conn, err := db.Connect()
```

`db.Connect()` 做了三件事：
1. 在配置的数据目录下创建 SQLite 数据库文件（如 `.opencode/opencode.db`）
2. 设置性能 Pragma（WAL 模式、外键约束、页缓存）
3. 通过 Goose 执行数据库迁移

数据库连接返回 `*sql.DB`，作为 App 初始化的核心依赖。

### 3.4 初始化顺序的设计考量

这个顺序不是随意的 -- 每一步的输出是下一步的输入：

| 步骤 | 输出 | 消费者 |
|------|------|--------|
| 目录处理 | `cwd` 路径 | config.Load |
| config.Load | 全局配置单例 | db.Connect, app.New |
| db.Connect | `*sql.DB` 连接 | app.New |
| app.New | `*App` 实例 | initMCPTools, TUI/NonInteractive |
| initMCPTools | MCP 工具列表 | CoderAgent |

---

## 4. App 初始化 -- 依赖组装

### 4.1 App 结构体

```go
type App struct {
    Sessions    session.Service      // 会话管理
    Messages    message.Service      // 消息管理
    History     history.Service      // 文件编辑历史
    Permissions permission.Service   // 权限管理
    CoderAgent  agent.Service        // 编码 Agent
    LSPClients  map[string]*lsp.Client  // LSP 客户端集合
    clientsMutex      sync.RWMutex       // LSP 客户端读写锁
    watcherCancelFuncs []context.CancelFunc // watcher 取消函数列表
    cancelFuncsMutex   sync.Mutex         // 取消函数互斥锁
    watcherWG          sync.WaitGroup     // watcher 等待组
}
```

App 是整个应用的核心容器，持有所有顶层 Service 的引用。它不是依赖注入容器（没有反射、没有自动装配），而是手动组装。

### 4.2 New() 组装过程

```go
func New(ctx context.Context, conn *sql.DB) (*App, error) {
    q := db.New(conn)                          // sqlc 生成的 Queries 对象
    sessions := session.NewService(q)           // 会话 Service
    messages := message.NewService(q)           // 消息 Service
    files := history.NewService(q, conn)        // 文件历史 Service

    app := &App{
        Sessions:    sessions,
        Messages:    messages,
        History:     files,
        Permissions: permission.NewPermissionService(),  // 无外部依赖
        LSPClients:  make(map[string]*lsp.Client),
    }

    app.initTheme()               // 根据配置初始化 TUI 主题
    go app.initLSPClients(ctx)    // 后台异步初始化 LSP 客户端

    app.CoderAgent, err = agent.NewAgent(
        config.AgentCoder,
        app.Sessions,
        app.Messages,
        agent.CoderAgentTools(     // 组装 Agent 可用的工具集
            app.Permissions,
            app.Sessions,
            app.Messages,
            app.History,
            app.LSPClients,
        ),
    )
    return app, nil
}
```

组装依赖图：

```mermaid
graph TB
    DB["*sql.DB"] --> Q["db.Queries"]
    Q --> Sessions["session.Service"]
    Q --> Messages["message.Service"]
    DB --> History["history.Service"]

    Sessions --> Agent["agent.Service"]
    Messages --> Agent
    Permissions["permission.Service"] --> Agent
    History --> Agent
    LSPClients --> Agent

    Agent --> |"工具集"| Tools["CoderAgentTools"]
    Tools --> Bash["BashTool"]
    Tools --> Edit["EditTool"]
    Tools --> Glob["GlobTool"]
    Tools --> Grep["GrepTool"]
    Tools --> MCP["MCP Tools"]
    Tools --> Diag["DiagnosticsTool"]
```

关键设计决策：
- **LSP 客户端异步初始化**：`go app.initLSPClients(ctx)` 不阻塞 App 创建，LSP 就绪可能需要数十秒
- **Agent 工具注入**：`CoderAgentTools()` 在 App.New 中被调用，但其中 MCP 工具（`GetMcpTools`）也是延迟获取的，TUI 启动后由 `initMCPTools` 异步填充
- **无 DI 框架**：所有依赖手动传入，代码可读性高，但组件增加时 `New()` 函数参数会膨胀

### 4.3 LSP 客户端初始化

LSP 初始化在后台 goroutine 中完成，每个 LSP 服务器独立初始化：

```text
遍历配置中的 LSP 服务器
    → 每个 LSP 启动独立 goroutine
        → 创建 LSP Client
        → 30s 超时初始化
        → 等待 Server Ready
        → 启动 Workspace Watcher
        → 注册 cancel 函数（用于 Shutdown）
```

LSP Client 还有崩溃重启机制：`runWorkspaceWatcher` 中注册了 `RecoverPanic`，崩溃后调用 `restartLSPClient` 重新创建 Client。

---

## 5. 交互模式启动

### 5.1 TUI 创建

```go
zone.NewGlobal()    // bubblezone 全局实例，用于 TUI 元素点击区域管理
program := tea.NewProgram(
    tui.New(app),
    tea.WithAltScreen(),   // 使用备用屏幕缓冲区，退出后恢复终端
)
```

`tui.New(app)` 将 App 注入到 TUI Model 中，TUI 通过 App 的 Service 方法执行操作。`WithAltScreen()` 确保退出后终端内容恢复原状。

### 5.2 订阅管道

交互模式的核心通信机制：Service 层通过 PubSub 发布事件，root.go 中的 goroutine 将这些事件转发为 `tea.Msg` 发送给 TUI。

```go
func setupSubscriptions(app *app.App, parentCtx context.Context) (chan tea.Msg, func()) {
    ch := make(chan tea.Msg, 100)  // 带 100 缓冲的消息通道

    setupSubscriber(ctx, &wg, "logging",    logging.Subscribe,       ch)
    setupSubscriber(ctx, &wg, "sessions",   app.Sessions.Subscribe,  ch)
    setupSubscriber(ctx, &wg, "messages",   app.Messages.Subscribe,  ch)
    setupSubscriber(ctx, &wg, "permissions",app.Permissions.Subscribe, ch)
    setupSubscriber(ctx, &wg, "coderAgent", app.CoderAgent.Subscribe, ch)

    // 返回消息通道和清理函数
    return ch, cleanupFunc
}
```

数据流：

```mermaid
graph LR
    subgraph Service 层
        S1[Session Service]
        S2[Message Service]
        S3[Permission Service]
        S4[CoderAgent Service]
        S5[Logging Service]
    end

    subgraph 桥接层
        CH["chan tea.Msg 缓冲 100"]
    end

    subgraph TUI 层
        TUI[Bubble Tea Program]
    end

    S1 -->|pubsub.Event| CH
    S2 -->|pubsub.Event| CH
    S3 -->|pubsub.Event| CH
    S4 -->|pubsub.Event| CH
    S5 -->|pubsub.Event| CH
    CH -->|program.Send| TUI
```

这是**单向数据流**设计 -- Service 是数据源（Producer），TUI 是纯消费者。TUI 的用户操作通过调用 App 的 Service 方法间接触发新事件。

### 5.3 消息转发 goroutine

root.go 启动一个独立 goroutine 负责将订阅通道中的事件转发到 TUI：

```go
go func() {
    defer tuiWg.Done()
    defer logging.RecoverPanic("TUI-message-handler", func() {
        attemptTUIRecovery(program)  // panic 时尝试退出 TUI
    })
    for {
        select {
        case <-tuiCtx.Done():
            return
        case msg, ok := <-ch:
            if !ok { return }
            program.Send(msg)
        }
    }
}()
```

`setupSubscriber` 中有慢消费者保护：如果通道写入超时 2 秒，消息会被丢弃并记录警告，而不是阻塞整个系统。

### 5.4 MCP 工具初始化

```go
func initMCPTools(ctx context.Context, app *app.App) {
    go func() {
        defer logging.RecoverPanic("MCP-goroutine", nil)
        ctxWithTimeout, cancel := context.WithTimeout(ctx, 30*time.Second)
        defer cancel()
        agent.GetMcpTools(ctxWithTimeout, app.Permissions)
    }()
}
```

MCP 工具初始化在独立 goroutine 中进行，30 秒超时。这意味着 TUI 启动时 MCP 工具可能尚未就绪，用户前几条消息可能无法使用 MCP 工具。`initMCPTools` 对交互模式和非交互模式都会执行。

---

## 6. 非交互模式

当指定 `-p` 标志时进入非交互模式，适用于脚本集成和 CI/CD 管道：

```go
func (a *App) RunNonInteractive(ctx context.Context, prompt string, outputFormat string, quiet bool) error {
    // 1. 可选 spinner
    if !quiet {
        spinner = format.NewSpinner("Thinking...")
        spinner.Start()
    }

    // 2. 创建会话（标题截断到 100 字符）
    sess, _ := a.Sessions.Create(ctx, "Non-interactive: " + prompt[:100])

    // 3. 自动批准所有权限 -- 关键设计
    a.Permissions.AutoApproveSession(sess.ID)

    // 4. 运行 Agent 并阻塞等待结果
    done, _ := a.CoderAgent.Run(ctx, sess.ID, prompt)
    result := <-done

    // 5. 格式化输出
    fmt.Println(format.FormatOutput(content, outputFormat))
}
```

关键设计决策：
- **自动批准权限**：`AutoApproveSession` 让该会话的所有工具调用（文件读写、Bash 命令执行）自动通过权限检查，无需人工确认
- **同步阻塞**：`<-done` 阻塞等待 Agent 完成，不同于交互模式的异步事件驱动
- **Spinner 实现**：使用独立的 `tea.Program`（Bubble Tea），输出到 stderr，不干扰 stdout 的正式输出

输出格式通过 `FormatOutput` 处理：`text` 模式直接输出，`json` 模式包装为 `{"response": "..."}` 格式。

---

## 7. App 生命周期与优雅关闭

### 7.1 Shutdown 流程

```go
func (app *App) Shutdown() {
    // 1. 取消所有 LSP Workspace Watcher goroutine
    app.cancelFuncsMutex.Lock()
    for _, cancel := range app.watcherCancelFuncs {
        cancel()
    }
    app.cancelFuncsMutex.Unlock()

    // 等待所有 watcher 退出
    app.watcherWG.Wait()

    // 2. 逐个关闭 LSP 客户端（5s 超时）
    app.clientsMutex.RLock()
    clients := make(map[string]*lsp.Client, len(app.LSPClients))
    maps.Copy(clients, app.LSPClients)
    app.clientsMutex.RUnlock()

    for name, client := range clients {
        shutdownCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
        client.Shutdown(shutdownCtx)
        cancel()
    }
}
```

### 7.2 交互模式的清理顺序

root.go 中的 cleanup 函数按特定顺序执行：

```go
cleanup := func() {
    app.Shutdown()     // 1. 停止 App 层资源（LSP、watcher）
    cancelSubs()       // 2. 取消所有 PubSub 订阅
    tuiCancel()        // 3. 取消消息转发 goroutine
    tuiWg.Wait()       // 4. 等待消息转发 goroutine 退出
}
```

清理顺序遵循**"先停生产者，再停消费者"**原则：

```mermaid
graph TB
    A["1. app.Shutdown"] -->|"停止 LSP 和 watcher"| B["2. cancelSubs"]
    B -->|"取消 PubSub 订阅"| C["3. tuiCancel"]
    C -->|"取消消息转发"| D["4. tuiWg.Wait"]
    D -->|"确认 goroutine 退出"| E["清理完成"]

    style A fill:#ffcccc
    style B fill:#ffddcc
    style C fill:#ffffcc
    style D fill:#ccffcc
```

`cancelSubs` 内部有超时保护：如果 goroutine 在 5 秒内未完成，强制关闭通道并记录警告。

### 7.3 非交互模式的清理

非交互模式通过 `defer app.Shutdown()` 确保清理。由于没有 TUI 和 PubSub 订阅，清理更简单：只需关闭 LSP 客户端和取消 watcher。

### 7.4 当前设计的局限

Shutdown 中没有关闭数据库连接（`*sql.DB.Close()`）。虽然 SQLite 在进程退出时会被操作系统回收，但优雅关闭应当显式释放资源。另外，没有注册 `SIGINT`/`SIGTERM` 信号处理，用户按 Ctrl+C 时依赖 Bubble Tea 的默认行为（发送 `tea.KeyMsg`）触发退出，而非走完整的 Shutdown 流程。

---

## 8. Schema 生成

### 8.1 独立工具程序

`cmd/schema/main.go` 是一个独立的 main 包，通过 `go run cmd/schema/main.go` 执行，生成 `opencode.json` 的 JSON Schema。

生成的 Schema 覆盖的配置字段：

| 字段 | 类型 | 说明 |
|------|------|------|
| `data` | object | 存储目录配置 |
| `wd` | string | 工作目录 |
| `debug` / `debugLSP` | boolean | 调试开关 |
| `contextPaths` | array | 上下文文件路径列表 |
| `tui` | object | TUI 主题配置 |
| `mcpServers` | object | MCP 服务器配置 |
| `providers` | object | LLM Provider 配置 |
| `agents` | object | Agent 配置 |
| `lsp` | object | LSP 服务器配置 |

### 8.2 动态枚举

Schema 中有两处动态枚举，从代码中提取而非硬编码：

1. **模型列表**：从 `models.SupportedModels` 提取所有支持的模型 ID
2. **Provider 列表**：硬编码已知 Provider 枚举（Anthropic、OpenAI、Gemini 等）

### 8.3 手动构建的维护成本

Schema 通过手动构建 `map[string]any` 生成，而非从 Go struct 反射推导。这导致 `Config` 结构体变更时需要同步更新 `generateSchema()` 函数。唯一的自动化保障是模型列表的动态提取。

---

## 9. 设计精妙之处

### 9.1 统一的 panic 恢复

每个关键 goroutine 都注册了 `RecoverPanic`，从 `main()` 到 LSP watcher 到 MCP 初始化到 TUI 消息处理。LSP watcher 甚至在 panic 后自动重启（`restartLSPClient`）。这种分层防御让单个组件的崩溃不会导致整个进程退出。

### 9.2 订阅管道的慢消费者保护

`setupSubscriber` 中的 `time.After(2 * time.Second)` 分支确保了如果 TUI 消费速度跟不上 Service 的事件生产速度，消息会被丢弃而不是阻塞 Service 层。这是一种背压（backpressure）策略 -- 丢弃旧事件以保证系统响应性。

### 9.3 非交互模式的自动权限批准

`AutoApproveSession` 在非交互模式下自动批准所有权限请求，使得管道集成无需人工干预。这个决策将"是否需要人工确认"从工具层面提升到了会话层面，简化了自动化场景。

### 9.4 单向数据流的 PubSub 桥接

Service 层通过 PubSub 发布事件 → root.go 中的 goroutine 转发 → TUI 消费。这种设计让 Service 层完全不知道 TUI 的存在，实现了 UI 与业务逻辑的解耦。TUI 想要新的数据源，只需添加一个新的 `setupSubscriber` 调用。

---

## 10. 局限与改进空间

| 问题 | 现状 | 影响 |
|------|------|------|
| 无信号处理 | 未注册 SIGINT/SIGTERM handler | Ctrl+C 可能跳过 Shutdown 清理 |
| 数据库连接未关闭 | Shutdown 中无 `db.Close()` | 依赖进程退出回收，非优雅关闭 |
| MCP 工具冷启动 | 异步初始化，30s 超时 | TUI 启动初期 MCP 工具不可用，用户无感知 |
| Schema 手动维护 | 与 Config struct 不同步 | Config 变更时可能遗漏 Schema 更新 |
| JSON 输出信息不足 | 只包含 `response` 字段 | 缺少 token 用量、费用、会话 ID 等元数据 |
| App.New 无优雅降级 | LSP/Agent 初始化失败直接返回 error | 任何一个 LSP 配置错误会导致整个应用无法启动 |
| 非交互模式无超时 | Agent 运行无全局超时限制 | LLM 无响应时进程可能无限挂起 |
