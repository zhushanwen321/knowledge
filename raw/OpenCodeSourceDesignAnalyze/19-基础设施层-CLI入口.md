# 19 - 基础设施层：CLI 入口深度分析

> **项目**: OpenCode (`/Users/zhushanwen/GitApp/opencode-ai`)
> **分析目标**: Cobra CLI 架构、命令路由、交互/非交互模式、标志处理、JSON 输出、Schema 生成
> **源文件**:
> - `main.go`
> - `cmd/root.go`
> - `cmd/schema/main.go`
> - `cmd/schema/README.md`

---

## 1. 设计概览

OpenCode 的 CLI 入口采用 **Cobra 框架**，但设计上非常极简——只有一个根命令，通过标志（flags）来区分交互模式和命令行模式。这种"单命令多标志"的设计与传统的多子命令 CLI（如 `git commit`, `git push`）有明显区别。

```mermaid
graph TB
    A[main.go] --> B[cmd.Execute]
    B --> C[rootCmd]

    C --> D{是否有 -p 标志?}
    D -->|是| E[非交互模式]
    D -->|否| F[交互模式 TUI]

    E --> G[app.RunNonInteractive]
    F --> H[tea.NewProgram TUI]

    C --> I[标志定义]
    I --> J[-d debug]
    I --> K[-c cwd]
    I --> L[-p prompt]
    I --> M[-f format]
    I --> N[-q quiet]
    I --> O[-v version]
    I --> P[-h help]
```

---

## 2. Cobra CLI 架构

### 2.1 极简的命令树

```
main.go
  └── cmd.Execute()
        └── rootCmd (唯一的命令)
              ├── -h, --help
              ├── -v, --version
              ├── -d, --debug
              ├── -c, --cwd
              ├── -p, --prompt
              ├── -f, --output-format
              └── -q, --quiet
```

与 Claude Code 相比：

| 维度 | OpenCode | Claude Code |
|------|----------|-------------|
| 子命令数量 | 0（只有根命令） | 多个（`/clear`, `/compact`, `/help` 等内部命令） |
| 标志数量 | 7 | 较少 |
| 模式切换 | `-p` 标志区分 | 自然进入非交互 |
| 框架 | Cobra + Bubble Tea | 自研 |

**设计评价**：OpenCode 选择了"少即是多"的策略。所有功能都通过 TUI 内的斜杠命令实现（如 `/compact`, `/model`），而非 CLI 子命令。这意味着 CLI 入口只负责 **启动应用**，业务逻辑全部在 TUI 内部处理。

### 2.2 程序入口

```go
func main() {
    defer logging.RecoverPanic("main", func() {
        logging.ErrorPersist("Application terminated due to unhandled panic")
    })
    cmd.Execute()
}
```

**设计细节**：`main()` 中唯一的逻辑是 panic 恢复钩子。所有业务逻辑都委托给 `cmd.Execute()`。这确保了即使 `Execute()` 内部发生 panic，错误信息也会被持久化到日志文件中。

### 2.3 标志初始化

```go
func init() {
    rootCmd.Flags().BoolP("help", "h", false, "Help")
    rootCmd.Flags().BoolP("version", "v", false, "Version")
    rootCmd.Flags().BoolP("debug", "d", false, "Debug")
    rootCmd.Flags().StringP("cwd", "c", "", "Current working directory")
    rootCmd.Flags().StringP("prompt", "p", "", "Prompt to run in non-interactive mode")
    rootCmd.Flags().StringP("output-format", "f", format.Text.String(), "Output format (text, json)")
    rootCmd.Flags().BoolP("quiet", "q", false, "Hide spinner in non-interactive mode")

    // 自定义补全
    rootCmd.RegisterFlagCompletionFunc("output-format", func(cmd *cobra.Command, args []string, toComplete string) ([]string, cobra.ShellCompDirective) {
        return format.SupportedFormats, cobra.ShellCompDirectiveNoFileComp
    })
}
```

**设计评价**：所有标志都在 `init()` 函数中定义，而非在命令的 `RunE` 中解析。这是 Cobra 的标准模式——定义和执行分离。自定义补全函数让 `opencode -f <TAB>` 可以自动补全支持的格式。

---

## 3. 命令执行流程

### 3.1 RunE 执行逻辑

```mermaid
flowchart TD
    A[RunE 入口] --> B{--help 已设置?}
    B -->|是| C[显示帮助]
    C --> D[返回]

    B -->|否| E{--version 已设置?}
    E -->|是| F[打印版本号]
    F --> D

    E -->|否| G[解析标志]
    G --> H[验证 format 参数]
    H --> I[切换到 cwd 目录]
    I --> J[config.Load cwd, debug]
    J --> K[db.Connect]
    K --> L[app.New ctx, conn]
    L --> M[initMCPTools]

    M --> N{prompt 不为空?}
    N -->|是| O[非交互模式]
    N -->|否| P[交互模式]

    O --> Q[app.RunNonInteractive]
    P --> R[tea.NewProgram TUI]
    R --> S[setupSubscriptions]
    S --> T[program.Run]
```

### 3.2 启动初始化顺序

```go
// 1. 目录处理
if cwd != "" {
    os.Chdir(cwd)
}
if cwd == "" {
    cwd = os.Getwd()
}

// 2. 配置加载（含环境变量探测）
cfg, err := config.Load(cwd, debug)

// 3. 数据库连接（含迁移执行）
conn, err := db.Connect()

// 4. 应用初始化（Services、Agent、LSP）
app, err := app.New(ctx, conn)

// 5. MCP 工具异步初始化
initMCPTools(ctx, app)
```

**设计洞察**：初始化顺序严格遵循依赖关系：配置 -> 数据库 -> 应用 -> MCP。每个步骤的输出都是下一个步骤的输入。

---

## 4. 交互模式 vs 非交互模式

### 4.1 模式选择

```go
// 非交互模式
if prompt != "" {
    return app.RunNonInteractive(ctx, prompt, outputFormat, quiet)
}

// 交互模式
zone.NewGlobal()
program := tea.NewProgram(tui.New(app), tea.WithAltScreen())
```

选择标准非常简单：**`-p` 标志是否存在**。

### 4.2 非交互模式

```go
func (a *App) RunNonInteractive(ctx context.Context, prompt string, outputFormat string, quiet bool) error {
    // 1. 显示 spinner（除非 quiet）
    spinner := format.NewSpinner("Thinking...")
    if !quiet { spinner.Start() }

    // 2. 创建会话
    sess, _ := a.Sessions.Create(ctx, "Non-interactive: " + prompt[:100])

    // 3. 自动批准所有权限
    a.Permissions.AutoApproveSession(sess.ID)

    // 4. 运行 Agent
    done, _ := a.CoderAgent.Run(ctx, sess.ID, prompt)
    result := <-done

    // 5. 输出结果
    fmt.Println(format.FormatOutput(content, outputFormat))
}
```

**设计评价**：非交互模式的关键设计是 **"自动批准权限"**（`AutoApproveSession`）。这意味着在管道模式下，所有工具调用（文件读写、bash 命令）都自动执行，无需用户确认。这对于 CI/CD 集成至关重要。

### 4.3 交互模式（TUI）

```mermaid
sequenceDiagram
    participant Main
    participant TUI
    participant PubSub
    participant App

    Main->>TUI: tea.NewProgram(tui.New(app))
    Main->>PubSub: setupSubscriptions(app)
    PubSub->>App: 订阅各 Service 的 Broker
    Main->>TUI: program.Run()

    loop TUI 事件循环
        TUI->>TUI: 处理用户输入
        App->>PubSub: 发布事件
        PubSub->>Main: 推送 tea.Msg
        Main->>TUI: program.Send(msg)
        TUI->>TUI: 更新视图
    end

    TUI-->>Main: 退出
    Main->>PubSub: cancel() + cleanup()
    Main->>App: Shutdown()
```

### 4.4 订阅管道

```go
func setupSubscriptions(app *app.App, parentCtx context.Context) (chan tea.Msg, func()) {
    ch := make(chan tea.Msg, 100)

    setupSubscriber(ctx, &wg, "logging", logging.Subscribe, ch)
    setupSubscriber(ctx, &wg, "sessions", app.Sessions.Subscribe, ch)
    setupSubscriber(ctx, &wg, "messages", app.Messages.Subscribe, ch)
    setupSubscriber(ctx, &wg, "permissions", app.Permissions.Subscribe, ch)
    setupSubscriber(ctx, &wg, "coderAgent", app.CoderAgent.Subscribe, ch)

    // 这些 pubsub 事件被转换为 tea.Msg 发送给 TUI
}
```

**设计洞察**：所有服务层事件都通过 PubSub 转发到 TUI 的消息通道，这是 **单向数据流** 的实现——Service 是数据源，TUI 是纯消费者，TUI 的操作通过调用 Service 方法触发新的数据变化。

### 4.5 清理顺序

```go
cleanup := func() {
    app.Shutdown()      // 1. 停止 LSP 客户端和 watcher
    cancelSubs()        // 2. 取消 PubSub 订阅
    tuiCancel()         // 3. 取消 TUI 消息处理器
    tuiWg.Wait()        // 4. 等待 TUI 消息处理器退出
}

result, err := program.Run()
cleanup()
```

**设计评价**：清理顺序遵循 **"先停止生产者，再停止消费者"** 的原则：
1. 先停止产生事件的组件（LSP、Agent）
2. 再取消订阅通道
3. 最后等待消息处理器完成

这避免了"生产者还在发消息，消费者通道已关闭"的 panic。

---

## 5. 标志处理详解

### 5.1 标志矩阵

| 标志 | 短标志 | 类型 | 默认值 | 用途 |
|------|--------|------|--------|------|
| `--help` | `-h` | bool | false | 显示帮助信息 |
| `--version` | `-v` | bool | false | 显示版本号 |
| `--debug` | `-d` | bool | false | 启用调试日志 |
| `--cwd` | `-c` | string | "" | 指定工作目录 |
| `--prompt` | `-p` | string | "" | 非交互模式的提示词 |
| `--output-format` | `-f` | string | "text" | 输出格式（text/json） |
| `--quiet` | `-q` | bool | false | 隐藏 spinner |

### 5.2 标志提取模式

```go
// 在 RunE 中直接通过 cmd.Flags().GetXXX 获取
debug, _ := cmd.Flags().GetBool("debug")
cwd, _ := cmd.Flags().GetString("cwd")
prompt, _ := cmd.Flags().GetString("prompt")
outputFormat, _ := cmd.Flags().GetString("output-format")
quiet, _ := cmd.Flags().GetBool("quiet")
```

**设计评价**：直接使用 `cmd.Flags().GetXXX()` 而非 `viper` 绑定标志值。这是 Cobra 的两种风格之一——另一种是通过 `viper.BindPFlag()` 将标志绑定到 Viper 配置树中。OpenCode 选择了更直接的方式，因为标志数量少且用途明确。

---

## 6. JSON 输出

### 6.1 输出格式验证

```go
// 验证 format 选项
if !format.IsValid(outputFormat) {
    return fmt.Errorf("invalid format option: %s\n%s", outputFormat, format.GetHelpText())
}
```

### 6.2 格式化输出

```go
func FormatOutput(content string, outputFormat string) string {
    switch outputFormat {
    case "json":
        // 返回 JSON 格式
        out, _ := json.Marshal(map[string]interface{}{
            "content": content,
        })
        return string(out)
    default:
        // 纯文本
        return content
    }
}
```

**设计评价**：JSON 输出仅包装 `content` 字段，不包含 token 用量、费用、会话 ID 等元数据。对于管道集成来说，这些信息可能很有价值。

**潜在改进**：可以扩展 JSON 输出以包含更多元数据：

```json
{
    "content": "...",
    "session_id": "...",
    "usage": {
        "prompt_tokens": 1000,
        "completion_tokens": 500,
        "cost": 0.012
    }
}
```

---

## 7. Schema 生成

### 7.1 用途

`cmd/schema/main.go` 是一个独立的工具程序，用于生成 OpenCode 配置文件的 JSON Schema：

```bash
go run cmd/schema/main.go > opencode.schema.json
```

生成的 Schema 可用于：
1. IDE 配置自动补全（VS Code 的 `json.schemas` 设置）
2. 配置验证
3. 文档生成

### 7.2 生成策略

```go
func generateSchema() map[string]any {
    schema := map[string]any{
        "$schema":     "http://json-schema.org/draft-07/schema#",
        "title":       "OpenCode Configuration",
        "description": "Configuration schema for the OpenCode application",
        "type":        "object",
        "properties":  map[string]any{},
    }

    // 手动构建每个字段的 schema
    schema["properties"].(map[string]any)["data"] = ...
    schema["properties"].(map[string]any)["mcpServers"] = ...
    schema["properties"].(map[string]any)["providers"] = ...
    schema["properties"].(map[string]any)["agents"] = ...
    schema["properties"].(map[string]any)["lsp"] = ...
    schema["properties"].(map[string]any)["tui"] = ...

    // 动态枚举
    modelEnum := []string{}
    for modelID := range models.SupportedModels {
        modelEnum = append(modelEnum, string(modelID))
    }
}
```

**设计评价**：Schema 是 **手动构建** 而非通过 Go struct 反射生成。这意味着每次 `Config` 结构体变更时，都需要同步更新 `generateSchema()` 函数。这是一个 **维护负担**。

### 7.3 动态枚举

Schema 中的模型枚举是动态从 `models.SupportedModels` 中提取的：

```go
modelEnum := []string{}
for modelID := range models.SupportedModels {
    modelEnum = append(modelEnum, string(modelID))
}
```

这是 Schema 生成中最有价值的设计——确保 Schema 始终与代码中支持的模型列表同步。

**潜在改进**：可以使用 Go 的 struct tag 或反射来自动生成大部分 Schema，减少手动维护成本。例如：

```go
type Config struct {
    Data Data `json:"data" jsonschema:"description=Storage configuration"`
}
```

然后使用 `github.com/invopop/jsonschema` 库自动生成。

---

## 8. MCP 工具初始化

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

**设计洞察**：MCP 工具初始化是异步的，不阻塞 TUI 启动。设置了 30 秒超时，避免无限期等待。这意味着 TUI 启动时 MCP 工具可能还没准备好，用户的前几条消息可能无法使用 MCP 工具。

---

## 9. 设计评价

### 9.1 优点

1. **极简 CLI**：单命令设计降低了复杂度，所有业务逻辑在 TUI 内
2. **清晰的初始化顺序**：配置 -> 数据库 -> 应用 -> MCP，依赖链明确
3. **优雅的清理**：先停生产者再停消费者，避免 race condition
4. **非交互模式自动批准权限**：适合 CI/CD 管道
5. **异步 MCP 初始化**：不阻塞 TUI 启动
6. **Panic 恢复**：`main()` 中的 defer 确保错误被记录
7. **Shell 补全**：`RegisterFlagCompletionFunc` 提供标志自动补全

### 9.2 潜在改进点

1. **缺少子命令**：如果有 `opencode config edit` 或 `opencode session list` 这样的子命令，用户可以在不启动 TUI 的情况下执行一些操作
2. **Schema 手动维护**：`generateSchema()` 与 `Config` 结构体手动同步，容易遗漏
3. **JSON 输出信息不足**：只包含 `content`，缺少 token 用量、费用等元数据
4. **缺少全局配置命令**：没有 `opencode config` 子命令来查看或修改全局配置
5. **无信号处理**：没有注册 `SIGINT` / `SIGTERM` handler，直接 `os.Exit(1)` 可能跳过清理
