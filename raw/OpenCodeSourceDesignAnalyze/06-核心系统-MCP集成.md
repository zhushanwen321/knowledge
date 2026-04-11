# 06 - 核心系统：MCP 集成（Model Context Protocol）

OpenCode 对 MCP（Model Context Protocol）的集成是一个教科书级的案例：它通过统一的工具抽象层，将外部 MCP Server 的能力无缝嵌入到 Agent 的工具链中，同时保持了与内置工具一致的权限控制和调用模式。

## 1. MCP 集成架构全景

```mermaid
graph TB
    subgraph "配置层"
        Config[.opencode.json<br/>mcpServers 配置]
    end

    subgraph "MCP 工具桥接层"
        GetMcpTools[GetMcpTools<br/>发现与注册]
        McpTool[mcpTool 结构体<br/>统一工具接口]
        RunTool[runTool 函数<br/>MCP 协议调用]
    end

    subgraph "MCP Server 类型"
        StdioServer[Stdio Server<br/>command + args]
        SseServer[SSE Server<br/>URL + headers]
    end

    subgraph "权限层"
        PermService[Permission Service<br/>请求用户授权]
    end

    subgraph "Agent 工具链"
        CoderTools[Coder Agent Tools]
        AgentTool[内置工具]
        ExtMcpTools[MCP 外部工具]
    end

    Config --> GetMcpTools
    GetMcpTools --> StdioServer
    GetMcpTools --> SseServer
    StdioServer --> McpTool
    SseServer --> McpTool
    McpTool --> PermService
    McpTool --> RunTool
    ExtMcpTools --> CoderTools
    AgentTool --> CoderTools
```

## 2. 配置模型与协议类型

```go
// /internal/config/config.go

type MCPType string

const (
    MCPStdio MCPType = "stdio"  // 通过标准输入输出通信
    MCPSse   MCPType = "sse"    // 通过 Server-Sent Events 通信
)

type MCPServer struct {
    Command string            `json:"command"`  // Stdio: 启动命令
    Env     []string          `json:"env"`      // Stdio: 环境变量
    Args    []string          `json:"args"`     // Stdio: 命令行参数
    Type    MCPType           `json:"type"`     // 传输类型
    URL     string            `json:"url"`      // SSE: 服务端 URL
    Headers map[string]string `json:"headers"`  // SSE: 自定义请求头
}
```

配置通过 `mcpServers` 字段在 `.opencode.json` 中定义：

```json
{
  "mcpServers": {
    "filesystem": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-filesystem", "/path/to/allow"]
    },
    "github": {
      "type": "sse",
      "url": "https://mcp.example.com/github",
      "headers": {"Authorization": "Bearer token"}
    }
  }
}
```

**设计评价**：支持两种传输协议是 MCP 规范的要求。Stdio 适合本地工具（如文件系统、数据库），SSE 适合远程服务（如 API 网关、云服务）。这种设计让 OpenCode 能适配整个 MCP 生态系统。

## 3. 工具发现与注册机制

### 3.1 启动时发现

MCP 工具的发现发生在 Agent 工具链构建阶段：

```go
// /internal/llm/agent/tools.go

func CoderAgentTools(permissions permission.Service, ...) []tools.BaseTool {
    ctx := context.Background()
    otherTools := GetMcpTools(ctx, permissions)  // ← 发现并创建 MCP 工具
    // ...
    return append(builtinTools, otherTools...)
}
```

### 3.2 发现流程

```mermaid
sequenceDiagram
    participant CT as CoderAgentTools
    participant GMT as GetMcpTools
    participant MC as MCP Client (Stdio/SSE)
    participant MS as MCP Server

    CT->>GMT: GetMcpTools(ctx, permissions)
    GMT->>GMT: 检查全局缓存 mcpTools
    alt 已缓存
        GMT-->>CT: 返回缓存的工具列表
    else 未缓存
        loop 遍历每个 mcpServer 配置
            GMT->>MC: 创建 Client (StdioMCPClient / SSEMCPClient)
            MC->>MS: Initialize(protocolVersion, clientInfo)
            MS-->>MC: InitializeResult
            MC->>MS: ListTools()
            MS-->>MC: ListToolsResult (工具列表)
            loop 每个 MCP 工具
                MC->>GMT: NewMcpTool(name, tool, permissions, config)
            end
            GMT->>GMT: 追加到 mcpTools 缓存
        end
        GMT-->>CT: 返回所有 MCP 工具
    end
```

核心代码：

```go
// /internal/llm/agent/mcp-tools.go

var mcpTools []tools.BaseTool  // 全局缓存

func GetMcpTools(ctx context.Context, permissions permission.Service) []tools.BaseTool {
    if len(mcpTools) > 0 {
        return mcpTools  // 全局缓存，避免重复初始化
    }

    for name, m := range config.Get().MCPServers {
        switch m.Type {
        case config.MCPStdio:
            c, err := client.NewStdioMCPClient(m.Command, m.Env, m.Args...)
            mcpTools = append(mcpTools, getTools(ctx, name, m, permissions, c)...)
        case config.MCPSse:
            c, err := client.NewSSEMCPClient(m.URL, client.WithHeaders(m.Headers))
            mcpTools = append(mcpTools, getTools(ctx, name, m, permissions, c)...)
        }
    }
    return mcpTools
}

func getTools(ctx context.Context, name string, m config.MCPServer, permissions permission.Service, c MCPClient) []tools.BaseTool {
    // 1. Initialize MCP 协议握手
    c.Initialize(ctx, mcp.InitializeRequest{
        Params: mcp.InitializeRequestParams{
            ProtocolVersion: mcp.LATEST_PROTOCOL_VERSION,
            ClientInfo:      mcp.Implementation{Name: "OpenCode", Version: version.Version},
        },
    })

    // 2. 获取工具列表
    tools, _ := c.ListTools(ctx, mcp.ListToolsRequest{})

    // 3. 为每个 MCP 工具创建桥接适配器
    var stdioTools []tools.BaseTool
    for _, t := range tools.Tools {
        stdioTools = append(stdioTools, NewMcpTool(name, t, permissions, m))
    }
    defer c.Close()
    return stdioTools
}
```

### 3.3 命名规则

MCP 工具的命名遵循 `<serverName>_<toolName>` 模式：

```go
func (b *mcpTool) Info() tools.ToolInfo {
    return tools.ToolInfo{
        Name:        fmt.Sprintf("%s_%s", b.mcpName, b.tool.Name),
        // 例如: "filesystem_read_file", "github_create_issue"
    }
}
```

**设计洞察**：使用前缀命名避免了不同 MCP Server 之间工具名冲突的问题。当多个 Server 都提供 `read_file` 工具时，`filesystem_read_file` 和 `database_read_file` 可以共存。

## 4. MCP 工具桥接模式

### 4.1 统一接口适配器

`mcpTool` 结构体实现了 `tools.BaseTool` 接口，将 MCP 协议适配到 OpenCode 的工具系统：

```go
// /internal/llm/agent/mcp-tools.go

type mcpTool struct {
    mcpName     string              // Server 名称（前缀）
    tool        mcp.Tool            // 原始 MCP 工具定义
    mcpConfig   config.MCPServer    // 连接配置
    permissions permission.Service  // 权限服务
}

// 实现 BaseTool 接口
func (b *mcpTool) Info() tools.ToolInfo { ... }
func (b *mcpTool) Run(ctx context.Context, params tools.ToolCall) (tools.ToolResponse, error) { ... }
```

### 4.2 工具调用全流程

```mermaid
sequenceDiagram
    participant LLM as LLM
    participant AG as Agent
    participant MT as mcpTool
    participant PS as Permission Service
    participant MC as MCP Client
    participant MS as MCP Server

    LLM->>AG: 返回 tool_use: filesystem_read_file
    AG->>MT: Run(ctx, ToolCall{Name: "filesystem_read_file", Input: {...}})
    MT->>PS: Request(CreatePermissionRequest{<br/>  ToolName: "filesystem_read_file",<br/>  Action: "execute",<br/>  Description: "..."<br/>})
    PS->>PS: 检查权限策略
    alt 权限拒绝
        PS-->>MT: false
        MT-->>AG: ToolResponse{IsError: true, Content: "permission denied"}
    else 权限允许
        PS-->>MT: true
        MC->>MC: Initialize(protocolVersion, clientInfo)
        MC->>MS: CallTool(name, arguments)
        MS-->>MC: CallToolResult
        MC->>MC: Close()
        MC-->>MT: 结果内容
        MT-->>AG: ToolResponse{Content: "..."}
    end
    AG-->>LLM: 工具结果作为 tool 角色消息
```

### 4.3 权限控制

**这是 MCP 集成中最关键的安全设计**。MCP 工具的执行必须经过权限系统，与内置工具完全一致：

```go
// /internal/llm/agent/mcp-tools.go

func (b *mcpTool) Run(ctx context.Context, params tools.ToolCall) (tools.ToolResponse, error) {
    sessionID, messageID := tools.GetContextValues(ctx)

    // 构造权限请求
    permissionDescription := fmt.Sprintf(
        "execute %s with the following parameters: %s",
        b.Info().Name, params.Input,
    )

    // 请求用户授权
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

    // 授权通过后执行 MCP 调用
    // ...
}
```

**设计评价**：MCP 工具与内置工具使用**完全相同的权限模型**。这意味着：
- 用户可以像批准 `bash` 命令一样批准 MCP 工具调用
- 权限策略（如"总是允许"、"每次询问"、"总是拒绝"）对 MCP 工具同样有效
- 没有特权升级的风险 —— MCP 工具不能绕过权限系统

### 4.4 运行时 MCP Client 创建

每次调用 MCP 工具时都会创建新的 Client：

```go
switch b.mcpConfig.Type {
case config.MCPStdio:
    c, err := client.NewStdioMCPClient(
        b.mcpConfig.Command,
        b.mcpConfig.Env,
        b.mcpConfig.Args...,
    )
    return runTool(ctx, c, b.tool.Name, params.Input)
case config.MCPSse:
    c, err := client.NewSSEMCPClient(
        b.mcpConfig.URL,
        client.WithHeaders(b.mcpConfig.Headers),
    )
    return runTool(ctx, c, b.tool.Name, params.Input)
}
```

`runTool` 内部也会进行 Initialize 握手：

```go
func runTool(ctx context.Context, c MCPClient, toolName string, input string) (tools.ToolResponse, error) {
    defer c.Close()  // 调用完成后关闭连接

    // Initialize 握手
    initRequest := mcp.InitializeRequest{}
    initRequest.Params.ProtocolVersion = mcp.LATEST_PROTOCOL_VERSION
    initRequest.Params.ClientInfo = mcp.Implementation{
        Name:    "OpenCode",
        Version: version.Version,
    }
    _, err := c.Initialize(ctx, initRequest)

    // 调用工具
    toolRequest := mcp.CallToolRequest{}
    toolRequest.Params.Name = toolName
    var args map[string]any
    json.Unmarshal([]byte(input), &args)
    toolRequest.Params.Arguments = args
    result, err := c.CallTool(ctx, toolRequest)

    // 解析响应内容
    output := ""
    for _, v := range result.Content {
        if v, ok := v.(mcp.TextContent); ok {
            output = v.Text
        } else {
            output = fmt.Sprintf("%v", v)
        }
    }
    return tools.NewTextResponse(output), nil
}
```

**设计评价：这是一个有争议的选择**。

**优点**：
- **完全隔离**：每次调用独立，互不干扰
- **错误恢复**：一次调用失败不影响后续调用
- **简单可靠**：无需管理连接池、心跳、重连等

**缺点**：
- **性能开销**：每次调用都经历 `NewClient → Initialize → CallTool → Close` 全流程
- **Stdio Server 启动成本**：对于 Node.js 编写的 MCP Server，每次调用都要启动 Node 进程
- **状态丢失**：无法利用 MCP Server 的内部缓存或状态

**可能的优化方向**：引入连接池，对频繁调用的 MCP Server 保持长连接。

## 5. MCP 工具 vs 内置工具对比

| 维度 | 内置工具 | MCP 工具 |
|------|----------|----------|
| 定义位置 | Go 代码中实现 | 外部 Server 动态注册 |
| 工具注册 | 编译时确定 | 运行时发现 |
| 调用方式 | 直接调用 Go 函数 | 通过 MCP 协议 RPC |
| 连接管理 | 无需连接 | 每次调用创建/销毁连接 |
| 权限控制 | Permission Service | 同一个 Permission Service |
| 错误处理 | Go error | MCP 协议错误 + Go error |
| 响应格式 | 直接返回 | JSON → TextContent 转换 |
| 生命周期 | 与应用相同 | 调用级生命周期 |
| 性能 | 纳秒级 | 毫秒到秒级（进程启动） |

## 6. 安全控制与权限模型

MCP 工具的安全控制体现在多个层面：

### 6.1 权限层

如上所述，所有 MCP 工具调用都经过 `permission.Service` 审批。用户的权限策略（allow/deny/ask）统一适用。

### 6.2 传输层

Stdio 模式下，MCP Server 作为子进程运行，受限于：
- 操作系统文件权限
- 进程隔离
- 命令和参数由配置固定指定

SSE 模式下：
- 支持自定义 Headers（可用于认证）
- HTTPS 传输加密
- URL 由配置固定指定

### 6.3 工具描述层

MCP Server 声明的工具描述（`tool.Description`）直接传递给 LLM，作为 Agent 决策的依据。这意味着工具的行为边界在自然语言层面就已传达。

## 7. 配置加载流程

```mermaid
flowchart TD
    A[应用启动] --> B[Load config]
    B --> C[读取全局配置 ~/.opencode/.opencode.json]
    C --> D[合并本地配置 ./.opencode.json]
    D --> E[环境变量覆盖]
    E --> F[解析 mcpServers]
    F --> G{每个 server 的 type?}
    G -->|空| H[默认设为 stdio]
    G -->|stdio| I[验证 command 存在]
    G -->|sse| J[验证 url 非空]
    H --> I
    I --> K[配置验证完成]
    J --> K
    K --> L[Agent 初始化时调用 GetMcpTools]
```

默认类型推导：

```go
// /internal/config/config.go

func applyDefaultValues() {
    for k, v := range cfg.MCPServers {
        if v.Type == "" {
            v.Type = MCPStdio  // 未指定时默认 stdio
            cfg.MCPServers[k] = v
        }
    }
}
```

## 8. MCPClient 接口抽象

OpenCode 定义了简洁的接口来抽象 MCP Client 的差异：

```go
// /internal/llm/agent/mcp-tools.go

type MCPClient interface {
    Initialize(ctx context.Context, request mcp.InitializeRequest) (*mcp.InitializeResult, error)
    ListTools(ctx context.Context, request mcp.ListToolsRequest) (*mcp.ListToolsResult, error)
    CallTool(ctx context.Context, request mcp.CallToolRequest) (*mcp.CallToolResult, error)
    Close() error
}
```

**设计洞察**：这个接口只暴露了 MCP 协议的核心操作。`mark3labs/mcp-go` 库的 `StdioMCPClient` 和 `SSEMCPClient` 都实现了这个接口，因此 OpenCode 的代码可以透明地处理两种传输模式。

## 9. 设计评价

### 优势

1. **透明集成**：MCP 工具与内置工具对 Agent 完全透明，LLM 看到的只是"又一个工具"
2. **统一权限**：相同的 Permission Service 控制所有工具，无需为 MCP 单独设计权限模型
3. **全局缓存**：工具发现结果缓存到全局变量，避免重复初始化
4. **命名隔离**：`serverName_toolName` 命名约定自然避免冲突
5. **协议合规**：正确实现了 MCP 的 Initialize 握手流程

### 局限

1. **无连接复用**：每次调用都重新创建 Client，对 Stdio Server 尤其低效
2. **工具列表固定**：MCP 工具在 Agent 启动时发现，运行时新增的工具不会被感知
3. **单内容类型处理**：只处理 `TextContent`，忽略了 `ImageContent`、`ResourceContent` 等
4. **错误信息丢失**：MCP 工具的错误详情可能被简化为字符串

### 改进建议

```
当前:  调用 → NewClient → Initialize → CallTool → Close
优化:  池化: NewClient → Initialize → [CallTool]* → Close (复用连接)
```
