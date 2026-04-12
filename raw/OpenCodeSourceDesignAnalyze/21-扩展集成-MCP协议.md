# 21 - 扩展集成：MCP 协议（Model Context Protocol）

MCP（Model Context Protocol）是 opencode-ai 的核心扩展机制：通过统一的 BaseTool 抽象层，将外部 MCP Server 的能力无缝嵌入 Agent 工具链，同时保持与内置工具完全一致的权限控制。整个集成仅用了一个 Go 文件（`mcp-tools.go`，约 200 行）就完成了发现、注册、桥接、调用全链路。

## 1. MCP 在架构中的位置

MCP 集成横跨三个层次：配置层（定义 Server 连接参数）、工具桥接层（将 MCP 协议适配到 BaseTool 接口）、Agent 层（MCP 工具与内置工具对等混合）。

```mermaid
graph TB
    subgraph 配置层
        GlobalConfig[全局配置 ~/.opencode.json]
        LocalConfig[项目配置 ./.opencode.json]
        MergedConfig[合并后的 MCPServers map]
    end

    subgraph 工具桥接层
        GetMcpTools[GetMcpTools: 发现并缓存]
        McpToolStruct[mcpTool: 实现 BaseTool]
        RunTool[runTool: 协议调用]
        MCPClientIface[MCPClient 接口]
    end

    subgraph 传输层
        StdioClient[StdioMCPClient]
        SSEClient[SSEMCPClient]
    end

    subgraph Agent 工具链
        BuiltinTools[内置工具: Bash/Edit/Glob...]
        McpTools[MCP 外部工具]
        CoderAgent[Coder Agent]
    end

    GlobalConfig --> MergedConfig
    LocalConfig --> MergedConfig
    MergedConfig --> GetMcpTools
    GetMcpTools --> StdioClient
    GetMcpTools --> SSEClient
    StdioClient --> MCPClientIface
    SSEClient --> MCPClientIface
    MCPClientIface --> McpToolStruct
    McpToolStruct --> RunTool
    BuiltinTools --> CoderAgent
    McpTools --> CoderAgent
```

关键设计决策：MCP 工具与内置工具在 Agent 眼中没有任何区别。LLM 看到的只是 `filesystem_read_file`、`bash` 等工具名称和参数 schema，不知道也不需要知道哪些是本地实现的、哪些是远程 MCP Server 提供的。

## 2. 配置驱动：声明式 Server 定义

### 2.1 配置结构

配置在 `.opencode.json` 的 `mcpServers` 字段中声明，支持全局配置和项目级配置合并：

```json
{
  "mcpServers": {
    "filesystem": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-filesystem", "/path"],
      "env": ["NODE_ENV=production"]
    },
    "github": {
      "type": "sse",
      "url": "https://mcp.example.com/github",
      "headers": {"Authorization": "Bearer token"}
    }
  }
}
```

对应的 Go 结构体：

```go
type MCPServer struct {
    Command string            `json:"command"`  // Stdio: 启动命令
    Env     []string          `json:"env"`      // Stdio: 环境变量
    Args    []string          `json:"args"`     // Stdio: 命令行参数
    Type    MCPType           `json:"type"`     // 传输类型: stdio 或 sse
    URL     string            `json:"url"`      // SSE: 服务端 URL
    Headers map[string]string `json:"headers"`  // SSE: 自定义请求头
}
```

配置加载流程使用 viper 实现两级合并：先读取全局配置（`~/.opencode.json`），再用 `MergeConfigMap` 合并项目级配置（`./.opencode.json`）。项目级配置覆盖全局配置中的同名字段。

### 2.2 默认类型推导

未指定 `type` 时默认为 `stdio`：

```go
func applyDefaultValues() {
    for k, v := range cfg.MCPServers {
        if v.Type == "" {
            v.Type = MCPStdio
            cfg.MCPServers[k] = v
        }
    }
}
```

这个默认值设计反映了 MCP 生态的实际情况：大多数 MCP Server 是本地命令行工具（用 Node.js 或 Python 编写），通过 stdio 通信是最常见的模式。

### 2.3 两种传输协议的适用场景

| 传输协议 | 连接方式 | 适用场景 | 典型实现 |
|---------|---------|---------|---------|
| `stdio` | 启动子进程，通过 stdin/stdout 通信 | 本地工具：文件系统、数据库、Git 操作 | `npx @modelcontextprotocol/server-filesystem` |
| `sse` | HTTP 连接，Server-Sent Events | 远程服务：API 网关、云服务、企业内部服务 | `https://mcp.example.com/github` |

## 3. 工具发现与注册

### 3.1 启动时发现流程

MCP 工具的发现发生在两个时机：首次构建 Agent 工具链时（同步），以及后台 goroutine 预热时（异步）。

```mermaid
sequenceDiagram
    participant CMD as root.go
    participant APP as App.New
    participant CAT as CoderAgentTools
    participant GMT as GetMcpTools
    participant MC as MCPClient
    participant MS as MCP Server

    CMD->>APP: App.New(ctx, conn)
    APP->>CAT: CoderAgentTools(permissions, ...)
    CAT->>GMT: GetMcpTools(ctx, permissions)
    GMT->>GMT: 检查 mcpTools 全局缓存
    alt 已缓存
        GMT-->>CAT: 返回缓存
    else 未缓存，首次调用
        GMT-->>CAT: 返回空列表
    end

    Note over CMD: 同时启动后台 goroutine
    CMD->>GMT: initMCPTools(ctx, app)
    Note over GMT: 30s 超时
    loop 遍历每个 MCPServer
        GMT->>MC: 创建 Client
        MC->>MS: Initialize(握手)
        MS-->>MC: InitializeResult
        MC->>MS: ListTools()
        MS-->>MC: Tool 列表
        loop 每个 Tool
            GMT->>GMT: NewMcpTool(name, tool, ...)
        end
        MC->>MC: Close()
    end
    Note over GMT: 写入 mcpTools 全局缓存
```

这里有一个值得注意的时序设计：

1. `CoderAgentTools` 在 `App.New` 中被同步调用，此时 `GetMcpTools` 可能返回空列表（首次调用时 MCP 还未初始化完成）
2. `initMCPTools` 在 `root.go` 中以独立 goroutine 启动，带 30 秒超时
3. 第二次调用 `GetMcpTools` 时（Agent 实际执行工具调用时），全局缓存已填充

这意味着 MCP 工具的发现是"尽力而为"的：如果 MCP Server 启动慢或不可达，Agent 仍然可以正常工作，只是少了那些 MCP 工具。

### 3.2 发现的核心代码

```go
func GetMcpTools(ctx context.Context, permissions permission.Service) []tools.BaseTool {
    if len(mcpTools) > 0 {
        return mcpTools  // 全局缓存，避免重复初始化
    }

    for name, m := range config.Get().MCPServers {
        switch m.Type {
        case config.MCPStdio:
            c, err := client.NewStdioMCPClient(m.Command, m.Env, m.Args...)
            // ...
            mcpTools = append(mcpTools, getTools(ctx, name, m, permissions, c)...)
        case config.MCPSse:
            c, err := client.NewSSEMCPClient(m.URL, client.WithHeaders(m.Headers))
            // ...
            mcpTools = append(mcpTools, getTools(ctx, name, m, permissions, c)...)
        }
    }
    return mcpTools
}
```

`getTools` 函数完成协议握手和工具列表获取：

```go
func getTools(ctx context.Context, name string, m config.MCPServer, 
              permissions permission.Service, c MCPClient) []tools.BaseTool {
    // 1. 协议握手
    c.Initialize(ctx, initRequest)
    // 2. 获取工具列表
    tools, _ := c.ListTools(ctx, toolsRequest)
    // 3. 为每个工具创建桥接适配器
    for _, t := range tools.Tools {
        stdioTools = append(stdioTools, NewMcpTool(name, t, permissions, m))
    }
    defer c.Close()  // 发现完成后关闭连接
    return stdioTools
}
```

### 3.3 命名规则与冲突避免

MCP 工具的命名遵循 `<serverName>_<toolName>` 模式：

```go
func (b *mcpTool) Info() tools.ToolInfo {
    return tools.ToolInfo{
        Name: fmt.Sprintf("%s_%s", b.mcpName, b.tool.Name),
        // 例: "filesystem_read_file", "github_create_issue"
    }
}
```

这个命名约定解决了两个问题：(1) 不同 MCP Server 之间的工具名冲突（多个 Server 都可能有 `read` 工具）；(2) MCP 工具与内置工具的命名区分（内置工具是 `bash`、`edit`，MCP 工具总是带前缀）。

## 4. 工具调用桥接：mcpTool 适配器

### 4.1 统一接口适配

`mcpTool` 结构体是 MCP 集成的核心适配器，将 MCP 协议适配到 opencode-ai 的 `BaseTool` 接口：

```go
type mcpTool struct {
    mcpName     string              // Server 名称（前缀）
    tool        mcp.Tool            // 原始 MCP 工具定义
    mcpConfig   config.MCPServer    // 连接配置（每次调用时使用）
    permissions permission.Service  // 权限服务
}
```

它实现了 `BaseTool` 接口的两个方法：

- `Info()` -- 返回工具元信息（名称、描述、参数 schema），供 LLM 决定是否调用
- `Run(ctx, params)` -- 执行工具调用，返回 `ToolResponse`

### 4.2 完整调用流程

```mermaid
sequenceDiagram
    participant LLM as LLM
    participant AG as Agent 循环
    participant MT as mcpTool
    participant PS as Permission Service
    participant MC as MCP Client (新建)
    participant MS as MCP Server

    LLM->>AG: tool_use: filesystem_read_file
    AG->>MT: Run(ctx, ToolCall{Name, Input})
    MT->>PS: Request(ToolName, Action, Params)
    alt 权限拒绝
        PS-->>MT: false
        MT-->>AG: ToolResponse{IsError, permission denied}
    else 权限允许
        PS-->>MT: true
        MT->>MC: 新建 StdioMCPClient/SSEMCPClient
        MC->>MS: Initialize(协议握手)
        MS-->>MC: InitializeResult
        MC->>MS: CallTool(name, arguments)
        MS-->>MC: CallToolResult
        MC->>MC: Close()
        MC-->>MT: 结果内容
        MT-->>AG: ToolResponse{Content}
    end
    AG-->>LLM: tool 角色（消息）
```

### 4.3 每次调用新建连接

这是 MCP 集成中最有争议的设计选择。`Run` 方法每次执行都会创建新的 MCP Client：

```go
func (b *mcpTool) Run(ctx context.Context, params tools.ToolCall) (tools.ToolResponse, error) {
    // 权限检查 ...
    switch b.mcpConfig.Type {
    case config.MCPStdio:
        c, _ := client.NewStdioMCPClient(b.mcpConfig.Command, b.mcpConfig.Env, b.mcpConfig.Args...)
        return runTool(ctx, c, b.tool.Name, params.Input)
    case config.MCPSse:
        c, _ := client.NewSSEMCPClient(b.mcpConfig.URL, client.WithHeaders(b.mcpConfig.Headers))
        return runTool(ctx, c, b.tool.Name, params.Input)
    }
}
```

`runTool` 内部完成 Initialize → CallTool → Close 全流程：

```go
func runTool(ctx context.Context, c MCPClient, toolName string, input string) (tools.ToolResponse, error) {
    defer c.Close()

    c.Initialize(ctx, initRequest)       // 协议握手
    result, _ := c.CallTool(ctx, toolRequest)  // 调用工具
    // 解析响应 ...
    return tools.NewTextResponse(output), nil
}
```

这意味着每次工具调用的完整链路是：`NewClient → Initialize → CallTool → Close`。

### 4.4 MCPClient 接口抽象

opencode-ai 定义了一个精简的接口来屏蔽 Stdio 和 SSE 的差异：

```go
type MCPClient interface {
    Initialize(ctx context.Context, request mcp.InitializeRequest) (*mcp.InitializeResult, error)
    ListTools(ctx context.Context, request mcp.ListToolsRequest) (*mcp.ListToolsResult, error)
    CallTool(ctx context.Context, request mcp.CallToolRequest) (*mcp.CallToolResult, error)
    Close() error
}
```

这个接口只暴露了 MCP 协议的三个核心操作（Initialize、ListTools、CallTool）加上 Close。`mark3labs/mcp-go` v0.17.0 库的 `StdioMCPClient` 和 `SSEMCPClient` 都满足这个接口，使得 `getTools` 和 `runTool` 可以对两种传输模式使用完全相同的逻辑。

## 5. 统一权限控制

MCP 工具的安全控制是集成设计中最关键的部分。所有 MCP 工具调用必须经过与内置工具完全相同的权限系统：

```go
func (b *mcpTool) Run(ctx context.Context, params tools.ToolCall) (tools.ToolResponse, error) {
    sessionID, messageID := tools.GetContextValues(ctx)

    permissionDescription := fmt.Sprintf(
        "execute %s with the following parameters: %s",
        b.Info().Name, params.Input,
    )

    p := b.permissions.Request(permission.CreatePermissionRequest{
        SessionID:   sessionID,
        Path:        config.WorkingDirectory(),
        ToolName:    b.Info().Name,
        Action:      "execute",
        Description: permissionDescription,
        Params:      params.Input,
    })

    if !p {
        return tools.NewTextErrorResponse("permission denied"), nil
    }
    // 授权通过后才执行 MCP 调用
}
```

权限请求中包含了工具名称和完整的参数内容，用户可以清楚看到 MCP 工具即将执行什么操作。这意味着：

- 用户的权限策略（总是允许 / 每次询问 / 总是拒绝）对 MCP 工具同样有效
- MCP 工具无法绕过权限系统
- 第三方 MCP Server 没有任何特权升级路径

## 6. 生命周期管理

### 6.1 全局缓存策略

MCP 工具列表使用包级变量缓存：

```go
var mcpTools []tools.BaseTool
```

`GetMcpTools` 检查这个变量是否非空来决定是否重新发现。缓存一旦填充，在进程生命周期内不会失效。这意味着：

- MCP Server 运行时新增的工具不会被感知
- MCP Server 下线后，已缓存的工具仍然会被尝试调用（会失败并返回错误）
- 配置热更新不会触发重新发现

### 6.2 连接生命周期对比

MCP 集成中存在两种不同粒度的连接生命周期：

| 阶段 | 连接用途 | 生命周期 | 触发时机 |
|------|---------|---------|---------|
| 工具发现 | Initialize + ListTools | 短连接，用完即关 | 应用启动 |
| 工具调用 | Initialize + CallTool | 短连接，用完即关 | 每次工具调用 |

两个阶段都是短连接模式。发现阶段的连接在 `getTools` 返回前通过 `defer c.Close()` 关闭；调用阶段的连接在 `runTool` 中通过 `defer c.Close()` 关闭。

### 6.3 启动初始化时序

```go
// root.go
func initMCPTools(ctx context.Context, app *app.App) {
    go func() {
        defer logging.RecoverPanic("MCP-goroutine", nil)
        ctxWithTimeout, cancel := context.WithTimeout(ctx, 30*time.Second)
        defer cancel()
        agent.GetMcpTools(ctxWithTimeout, app.Permissions)
    }()
}
```

MCP 初始化以独立 goroutine 运行，带 30 秒超时和 panic 恢复。这确保了即使某个 MCP Server 无法启动，也不会阻塞应用启动。

## 7. 设计精妙之处

**配置驱动的零代码扩展**。用户不需要写任何 Go 代码就能扩展工具能力。在配置文件中声明一个 MCP Server，重启后工具自动可用。这是 opencode-ai 对 MCP 生态的"拥抱"策略：直接复用已有的 MCP Server 生态。

**BaseTool 统一抽象**。整个 MCP 集成只需实现 `Info()` 和 `Run()` 两个方法。Agent 循环、消息格式化、LLM 工具定义生成等上层代码完全不需要知道工具是内置的还是 MCP 的。这种抽象的纯粹性使得扩展成本极低。

**容错性的渐进降级**。MCP 工具发现失败不会阻止应用启动，只会记录错误日志。Agent 工具链中内置工具始终可用，MCP 工具是增量添加。这种设计让 opencode-ai 在 MCP Server 不可用时仍然是一个完整的编码工具。

**统一的权限边界**。将 MCP 工具纳入与内置工具相同的权限系统，避免了"第三方工具比内置工具权限更大"的安全漏洞。用户的信任模型是一致的：批准或不批准某个操作，与工具来源无关。

## 8. 局限与权衡

**无连接复用**。每次工具调用都经历完整的 `NewClient → Initialize → CallTool → Close` 链路。对于 Stdio 模式的 MCP Server（通常是 Node.js 进程），这意味着每次调用都要启动新的进程、完成 JSON-RPC 握手、执行操作、关闭进程。这个开销在频繁调用场景下（如文件批量操作）会比较明显。

**工具列表静态缓存**。MCP 工具在启动时发现一次，缓存在包级变量中。运行时 MCP Server 新增或移除的工具不会被感知。如果需要热更新工具列表，需要重启 opencode-ai。

**单内容类型处理**。响应解析只处理 `mcp.TextContent`，忽略了 `ImageContent`、`EmbeddedResource` 等 MCP 协议支持的其他内容类型：

```go
for _, v := range result.Content {
    if v, ok := v.(mcp.TextContent); ok {
        output = v.Text
    } else {
        output = fmt.Sprintf("%v", v)  // 非文本内容转为字符串
    }
}
```

这意味着 MCP Server 返回的图片、嵌入式资源等丰富内容会被降级为纯文本表示。

**无重试机制**。MCP 调用失败直接返回错误，没有重试逻辑。对于 SSE 模式下的网络抖动场景，可能需要用户手动重试整个 Agent 操作。
