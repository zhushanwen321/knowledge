# 07-核心系统-MCP系统

> 6种标准传输 + OAuth认证 + Elicitation协议 + 开放工具扩展

---

## 系统概述

MCP (Model Context Protocol) 是 Anthropic 提出的开放协议，旨在解决 **AI 模型与外部工具/服务之间的标准化连接问题**。Claude Code 的 MCP 系统是整个产品架构中最具战略意义的设计之一——它将 Claude Code 从一个封闭的代码编辑工具，转变为 **可无限扩展的 AI 代理平台**。

核心设计目标：
1. **协议标准化**：让第三方服务无需修改 Claude Code 源码即可接入
2. **传输灵活性**：6 种标准传输类型 + 进程内传输 + proxy 包装，适配不同部署场景
3. **安全认证**：完整的 OAuth 2.0 PKCE 流程保护用户数据
4. **工具统一管理**：MCP 工具与内置工具对 Agent 完全透明

---

## 系统架构设计

### 整体分层架构

```mermaid
graph TB
    Agent["Agent (Claude Model)<br/>对 MCP 工具与内置工具无感知，统一调用"]
    ToolLayer["工具抽象层 (Tool)<br/>MCPTool | ListMcpResourcesTool | ReadMcpResourceTool"]
    ConnLayer["连接管理层<br/>MCPConnectionManager | useManageMCPConnections<br/>批量刷新 | 指数退避重连 | 工具/命令/资源同步"]
    TransportLayer["传输协议层 (Transport)<br/>Stdio | SSE | SSE-IDE | HTTP | WS | WS-IDE | SDK | InProcess"]
    AuthLayer["认证层 (Auth)<br/>OAuth 2.0 PKCE | XAA (跨应用访问) | 令牌缓存与刷新"]
    ConfigLayer["配置层 (Config)<br/>.mcp.json | claude-desktop.json | 企业策略 | Plugin MCP"]

    Agent --> ToolLayer
    ToolLayer --> ConnLayer
    ConnLayer --> TransportLayer
    TransportLayer --> AuthLayer
    AuthLayer --> ConfigLayer

    classDef layer fill:#e8f4fd,stroke:#2196F3,stroke-width:2px,color:#333
    class Agent,ToolLayer,ConnLayer,TransportLayer,AuthLayer,ConfigLayer layer
```

### 关键文件映射

| 层级 | 文件 | 职责 |
|------|------|------|
| 客户端核心 | `src/services/mcp/client.ts` (3348行) | 连接建立、传输创建、工具调用、错误处理 |
| 认证 | `src/services/mcp/auth.ts` (2465行) | OAuth 2.0 PKCE、令牌管理、XAA |
| 配置 | `src/services/mcp/config.ts` (1578行) | 多作用域配置、策略过滤、去重 |
| 类型 | `src/services/mcp/types.ts` | 所有配置 schema 和连接状态类型 |
| 连接管理 | `src/services/mcp/MCPConnectionManager.tsx` | React Context 提供者 |
| 连接 Hook | `src/services/mcp/useManageMCPConnections.ts` (1141行) | 重连、批处理更新、通道通知 |
| MCP 工具 | `src/tools/MCPTool/MCPTool.ts` | MCP 工具的基础定义 |
| 资源工具 | `src/tools/ListMcpResourcesTool/` | 资源发现 |
| 资源读取 | `src/tools/ReadMcpResourceTool/` | 资源内容读取 |
| 认证工具 | `src/tools/McpAuthTool/McpAuthTool.ts` | 未认证服务器的伪工具 |
| 命令 | `src/commands/mcp/mcp.tsx` | `/mcp` 命令入口 |
| 添加命令 | `src/commands/mcp/addCommand.ts` | `claude mcp add` CLI |
| 进程内传输 | `src/services/mcp/InProcessTransport.ts` | 内存通道，用于 Chrome/Computer Use |
| Elicitation | `src/services/mcp/elicitationHandler.ts` | MCP Elicitation 协议处理 |
| VSCode SDK | `src/services/mcp/vscodeSdkMcp.ts` | VSCode 扩展 SDK MCP |
| 名称规范化 | `src/services/mcp/normalization.ts` | MCP 工具/服务器名称规范化 |
| 环境变量展开 | `src/services/mcp/envExpansion.ts` | 配置中环境变量替换 |
| 通道白名单 | `src/services/mcp/channelAllowlist.ts` | Channel 服务器白名单 |
| UI 设置 | `src/components/mcp/MCPSettings.tsx` | MCP 设置界面 |
| 工具列表 | `src/components/mcp/MCPToolListView.tsx` | 服务器工具列表视图 |

---

## 核心模块详解

### 1. MCP 客户端实现 (client.ts)

**核心函数**: `connectToServer` — 使用 `lodash-es/memoize` 缓存连接，避免重复建立连接。`fetchToolsForClient`、`fetchResourcesForClient`、`fetchCommandsForClient` 则使用自定义的 `memoizeWithLRU`（带 LRU 淘汰的缓存），在服务器重连时通过 `cache.delete(name)` 主动清除。

```typescript
// client.ts: memoize 缓存连接
export const connectToServer = memoize(async (name, serverRef, ...) => {
  // 根据 serverRef.type 创建不同的传输
})
```

**精妙设计**：memoize 确保同一服务器配置只建立一次连接。当连接关闭时（`onclose`），缓存通过 `clearServerCache` 清除，下次调用会重建连接。

**工具调用超时管理**:
```typescript
// 默认超时 ~27.8 小时，可通过 MCP_TOOL_TIMEOUT 环境变量覆盖
const DEFAULT_MCP_TOOL_TIMEOUT_MS = 100_000_000
function getMcpToolTimeoutMs(): number {
  return parseInt(process.env.MCP_TOOL_TIMEOUT || '', 10) || DEFAULT_MCP_TOOL_TIMEOUT_MS
}
```

**连接批处理**：
```typescript
export function getMcpServerConnectionBatchSize(): number {
  return parseInt(process.env.MCP_SERVER_CONNECTION_BATCH_SIZE || '', 10) || 3
}
function getRemoteMcpServerConnectionBatchSize(): number {
  return parseInt(process.env.MCP_REMOTE_SERVER_CONNECTION_BATCH_SIZE || '', 10) || 20
}
```
本地 stdio 服务器并发度为 3（避免进程启动风暴），远程服务器为 20（网络 I/O 可高度并发）。

### 2. 传输协议体系

源码中 `TransportSchema` 定义了 6 种传输类型：`'stdio' | 'sse' | 'sse-ide' | 'http' | 'ws' | 'sdk'`。此外 `client.ts` 在 HTTP 传输基础上为 claude.ai 连接器包装了带认证的 proxy fetch，以及为 Chrome MCP 和 Computer Use MCP 提供了进程内传输（`InProcessTransport`）。

#### 2.1 Stdio 传输
**文件**: `client.ts` 中使用 `StdioClientTransport`

**解决的问题**：本地进程通信，最常见的 MCP 服务器部署方式。通过子进程启动 MCP 服务器，通过 stdin/stdout 传递 JSON-RPC 消息。

```typescript
transport = new StdioClientTransport({
  command: serverRef.command,
  args: serverRef.args,
  env: { ...subprocessEnv, ...serverRef.env },
})
```

**关键设计**：环境变量继承（`subprocessEnv()` 函数调用）确保子进程能访问 CLAUDE_CODE 相关配置。

#### 2.2 SSE (Server-Sent Events) 传输
**文件**: `client.ts` 中使用 `SSEClientTransport`

**解决的问题**：服务端主动推送场景。SSE 提供单向服务端→客户端流，适合实时通知推送。

除了标准 `sse` 类型外，还有 `sse-ide` 变体（`McpSSEIDEServerConfigSchema`），专用于 IDE 扩展集成，不需要 OAuth 认证。

**精妙设计**：SSE 的 `eventSourceInit.fetch` 不使用超时包装，因为 SSE 是持久连接：
```typescript
// 重要：EventSource 连接是持久的（无限期保持打开以接收事件）
// 应用 60 秒超时会杀死它。超时仅适用于单个 API 请求。
transportOptions.eventSourceInit = {
  fetch: async (url, init) => {
    // 无超时的 fetch
  },
}
```

#### 2.3 HTTP (Streamable HTTP) 传输
**文件**: `client.ts` 中使用 `StreamableHTTPClientTransport`

**解决的问题**：MCP 2025-03-26 规范定义的最新传输协议，支持请求-响应和服务器推送的双向通信。

**精妙设计**：MCP Streamable HTTP 规范要求客户端在每次 POST 时声明接受 JSON 和 SSE：
```typescript
const MCP_STREAMABLE_HTTP_ACCEPT = 'application/json, text/event-stream'

// wrapFetchWithTimeout 确保 Accept 头存在
const headers = new Headers(init?.headers)
if (!headers.has('accept')) {
  headers.set('accept', MCP_STREAMABLE_HTTP_ACCEPT)
}
```

**超时信号管理**：使用 `setTimeout` 而非 `AbortSignal.timeout()`，因为 Bun 运行时中后者的内存释放是延迟的：
```typescript
// 使用 setTimeout 而非 AbortSignal.timeout()，以便在完成后释放定时器
// AbortSignal.timeout 的内部定时器只在信号 GC 时释放，Bun 中是延迟的
// 每个请求 ~2.4KB 原生内存会残留 60 秒
const timer = setTimeout(c => c.abort(new DOMException('The operation timed out.', 'TimeoutError')), MCP_REQUEST_TIMEOUT_MS, controller)
timer.unref?.()
```

#### 2.4 WebSocket 传输
**文件**: `src/utils/mcpWebSocketTransport.ts`

**解决的问题**：双向实时通信，低延迟场景。Claude Code 支持两种 WebSocket 模式：
- `ws`：普通 WebSocket MCP 服务器
- `ws-ide`：IDE 扩展的内部 WebSocket 连接（独立传输类型 `McpWebSocketIDEServerConfigSchema`，携带 `X-Claude-Code-Ide-Authorization` 认证头）

**跨运行时兼容**：同时支持 Bun 原生 WebSocket 和 Node.js 的 `ws` 包：
```typescript
private isBun = typeof Bun !== 'undefined'

// Bun 使用 addEventListener，Node 使用 ws.on()
if (this.isBun) {
  nws.addEventListener('message', this.onBunMessage)
} else {
  nws.on('message', this.onNodeMessage)
}
```

#### 2.5 SDK 传输
**文件**: `src/services/mcp/SdkControlTransport.ts`

**解决的问题**：当 Claude Code 作为 SDK 被集成时，MCP 服务器运行在 SDK 进程中而非独立进程。需要特殊的桥接机制。

**架构设计**：

```mermaid
graph TB
    subgraph "CLI 进程"
        Client["MCP Client"]
        SdkClient["SdkControl<br/>ClientTransport"]
    end

    subgraph "SDK 进程"
        SdkServer["SdkControl<br/>ServerTransport"]
        Server["MCP Server"]
    end

    Client -->|"send JSON-RPC"| SdkClient
    SdkClient <-->|stdout 通信| SdkServer
    SdkServer -->|"forward JSON-RPC"| Server
    Server -->|"response"| SdkServer
    SdkServer <-->|stdout 通信| SdkClient
    SdkClient -->|"receive response"| Client

    classDef process fill:#e8f5e9,stroke:#4CAF50,stroke-width:2px,color:#333
    class Client,SdkClient,SdkServer,Server process
```

```typescript
// CLI 侧：将 JSON-RPC 包装为控制请求
class SdkControlClientTransport implements Transport {
  async send(message: JSONRPCMessage): Promise<void> {
    const response = await this.sendMcpMessage(this.serverName, message)
    if (this.onmessage) this.onmessage(response)
  }
}
```

#### 2.6 进程内传输 (InProcessTransport)

**文件**: `src/services/mcp/InProcessTransport.ts`

**解决的问题**：某些 MCP 服务器需要运行在 Claude Code 进程内部而非独立子进程，避免启动开销。目前用于两个场景：
- **Chrome MCP**：Claude for Chrome 浏览器控制，避免启动约 325MB 的子进程
- **Computer Use MCP**：屏幕操控 MCP 服务器

```typescript
// InProcessTransport.ts: 创建成对的内存传输通道
export function createLinkedTransportPair(): [Transport, Transport] {
  const a = new InProcessTransport()
  const b = new InProcessTransport()
  a._setPeer(b)
  b._setPeer(a)
  return [a, b]  // [clientTransport, serverTransport]
}
```

#### 2.7 Claude.ai Proxy 传输
**文件**: `client.ts` 中的 `createClaudeAiProxyFetch`

**解决的问题**：Claude Code 通过 claude.ai 网页配置的 MCP 连接器。这些连接器由组织管理员在 Web UI 中管理。底层仍使用 StreamableHTTPClientTransport，但在 fetch 层包装了 OAuth 认证和 401 重试逻辑。

**精妙设计**：401 重试机制防止令牌过期导致的级联失败：
```typescript
export function createClaudeAiProxyFetch(innerFetch: FetchLike): FetchLike {
  return async (url, init) => {
    const { response, sentToken } = await doRequest()
    if (response.status !== 401) return response
    
    // handleOAuth401Error 仅在令牌实际更改时返回 true
    const tokenChanged = await handleOAuth401Error(sentToken).catch(() => false)
    if (!tokenChanged) {
      // 另一个连接器可能已经刷新了令牌
      const now = getClaudeAIOAuthTokens()?.accessToken
      if (!now || now === sentToken) return response
    }
    // 重试
    return (await doRequest()).response
  }
}
```

**问题解答**：没有这个重试，30+ 个连接器会因为一个过期令牌同时 401，全部进入 15 分钟的 needs-auth 缓存，用户体验灾难性。

### 3. 连接管理与状态机

**文件**: `src/services/mcp/types.ts`

```typescript
export type MCPServerConnection =
  | ConnectedMCPServer   // 已连接，工具可用
  | FailedMCPServer      // 连接失败
  | NeedsAuthMCPServer   // 需要认证（HTTP 401 触发）
  | PendingMCPServer     // 正在重连
  | DisabledMCPServer    // 用户禁用
```

**指数退避重连**（`useManageMCPConnections.ts`）：
```typescript
const MAX_RECONNECT_ATTEMPTS = 5
const INITIAL_BACKOFF_MS = 1000
const MAX_BACKOFF_MS = 30000

// 退避策略：1s → 2s → 4s → 8s → 16s（上限 30s）
const backoffMs = Math.min(INITIAL_BACKOFF_MS * Math.pow(2, attempt - 1), MAX_BACKOFF_MS)
```

**批处理状态更新**：
```typescript
const MCP_BATCH_FLUSH_MS = 16  // 约 1 帧
// 16ms 窗口内的所有服务器更新合并为一次 setAppState 调用
```

**解决问题**：多个服务器并发连接时，每个完成都触发状态更新会导致大量重渲染。批处理将 N 次更新合并为 1 次。

### 4. 工具命名与隔离

**文件**: `src/services/mcp/mcpStringUtils.ts`（命名构建）+ `src/services/mcp/normalization.ts`（名称规范化）

```typescript
// normalization.ts: 名称规范化（mcpStringUtils.ts 中 import 使用）
export function normalizeNameForMCP(name: string): string { ... }

// mcpStringUtils.ts: MCP 工具命名格式：mcp__{server}__{tool}
export function getMcpPrefix(serverName: string): string {
  return `mcp__${normalizeNameForMCP(serverName)}__`
}

export function buildMcpToolName(serverName: string, toolName: string): string {
  return `${getMcpPrefix(serverName)}${normalizeNameForMCP(toolName)}`
}
```

**为什么这样设计**：
1. **命名空间隔离**：不同服务器的同名工具不会冲突（如 `mcp__github__create_issue` 和 `mcp__jira__create_issue`）
2. **权限控制**：可以针对特定服务器或工具设置权限规则
3. **前缀替换**：服务器重连时，通过前缀批量移除旧工具、插入新工具

```typescript
// useManageMCPConnections.ts: 前缀替换
const updatedTools = [...reject(mcp.tools, t => t.name?.startsWith(prefix)), ...tools]
```

### 5. MCP 认证系统 (auth.ts)

#### 5.1 OAuth 2.0 PKCE 流程

**核心类**: `ClaudeAuthProvider`

```typescript
export class ClaudeAuthProvider implements OAuthClientProvider {
  // 实现 MCP SDK 的 OAuthClientProvider 接口
  async tokens() { ... }
  async redirect_to_url(url) { ... }
  async on_tokens(tokens) { ... }
}
```

**PKCE 流程**：
1. 生成 `code_verifier`（随机字符串）
2. 计算 `code_challenge = SHA256(code_verifier)`
3. 浏览器跳转到授权 URL（携带 `code_challenge`）
4. 用户授权后回调带 `code`
5. 用 `code_verifier` 交换访问令牌

**为什么用 PKCE**：Claude Code 是公共客户端（无客户端密钥），PKCE 防止授权码拦截攻击。

#### 5.2 令牌缓存与刷新

**安全存储**：使用 `getSecureStorage()` 平台安全存储（macOS Keychain / Windows Credential Manager）

**缓存结构**：
```typescript
// auth.ts
mcpOAuth: {
  [serverKey]: {
    accessToken: string
    refreshToken: string
    expiresAt: number
    discoveryState: {  // OAuth 发现状态
      authorizationServerUrl: string
      resourceMetadataUrl: URL
    }
    stepUpScope?: string  // 升级授权范围
  }
}
```

**服务器键计算**：
```typescript
export function getServerKey(serverName: string, serverConfig): string {
  const configJson = jsonStringify({ type, url, headers })
  const hash = createHash('sha256').update(configJson).digest('hex').substring(0, 16)
  return `${serverName}|${hash}`
}
```

**解决问题**：同名服务器但不同 URL/配置 → 不同凭据。哈希确保配置变更时自动重新认证。

**令牌刷新策略**：
```typescript
// 最大重试次数
const MAX_LOCK_RETRIES = 5

// 锁文件防止并发刷新
// 非标准错误码归一化（Slack 等服务器）
const NONSTANDARD_INVALID_GRANT_ALIASES = new Set([
  'invalid_refresh_token',
  'expired_refresh_token',
  'token_expired',
])
```

**问题解答**：Slack 等 OAuth 服务器返回非标准错误码，不归一化会导致刷新失败被当作 `request_failed` 而非 `invalid_grant`，跳过令牌无效化逻辑。

#### 5.3 MCP 认证缓存

**文件**: `client.ts` 中的 MCP 认证缓存

```typescript
const MCP_AUTH_CACHE_TTL_MS = 15 * 60 * 1000 // 15 分钟

function getMcpAuthCachePath(): string {
  return join(getClaudeConfigHomeDir(), 'mcp-needs-auth-cache.json')
}
```

**解决问题**：服务器返回 401 后，标记为 `needs-auth`，15 分钟内不再尝试连接。避免对未配置凭据的服务器重复连接失败。

**写入序列化**：
```typescript
// 写入链防止并发读-改-写竞争
let writeChain = Promise.resolve()

function setMcpAuthCacheEntry(serverId: string): void {
  writeChain = writeChain.then(async () => {
    const cache = await getMcpAuthCache()
    cache[serverId] = { timestamp: Date.now() }
    await writeFile(cachePath, jsonStringify(cache))
    authCachePromise = null  // 使读取缓存失效
  })
}
```

### 6. XAA (Cross-App Access) 跨应用访问

**文件**: `src/services/mcp/xaa.ts`

**解决的问题**：企业环境中，用户已通过 IdP（身份提供商）登录，无需再次浏览器授权即可访问 MCP 服务器。

**技术链**：
```text
用户 IdP 登录 → id_token → RFC 8693 Token Exchange → ID-JAG → RFC 7523 JWT Bearer → MCP access_token
```

**精妙设计**：一次 IdP 登录，复用所有 XAA 配置的 MCP 服务器：
```typescript
// auth.ts: performMCPXaaAuth
// 1. 获取 IdP id_token（缓存，仅在过期时浏览器弹出）
// 2. Token Exchange（无浏览器）
// 3. JWT Bearer Grant（无浏览器）
// 4. 保存到与普通 OAuth 相同的 keychain 槽位
```

### 7. 配置管理

**文件**: `src/services/mcp/config.ts`

**多作用域配置**：
```typescript
export type ConfigScope = 'local' | 'user' | 'project' | 'dynamic' | 'enterprise' | 'claudeai' | 'managed'
```

| 作用域 | 来源 | 说明 |
|--------|------|------|
| `enterprise` | 企业管理策略 | 最高优先级，可 block/allow 服务器 |
| `project` | 项目 .mcp.json | 项目级配置 |
| `user` | 全局配置 | 用户级配置 |
| `local` | 本地项目配置 | 本地开发配置 |
| `claudeai` | claude.ai 网页配置 | 企业管理连接器 |
| `managed` | managed 远程策略 | 企业托管配置 |
| `dynamic` | 运行时动态添加 | 插件等运行时注入 |

**企业策略过滤**：
```typescript
export function filterMcpServersByPolicy<T>(configs: Record<string, T>): {
  allowed: Record<string, T>
  blocked: string[]
}
```

**服务器去重**：
```typescript
// dedupPluginMcpServers: 插件 MCP 服务器 vs 手动配置
// 基于签名去重（命令数组或 URL），手动配置优先
export function getMcpServerSignature(config): string | null {
  const cmd = getServerCommandArray(config)
  if (cmd) return `stdio:${jsonStringify(cmd)}`
  const url = getServerUrl(config)
  if (url) return `url:${unwrapCcrProxyUrl(url)}`
  return null
}
```

**解决问题**：用户手动配置了 Slack MCP 服务器，又安装了带 Slack MCP 的插件 → 只保留手动配置。

### 8. 官方注册表集成

**文件**: `src/services/mcp/officialRegistry.ts`

```typescript
export async function prefetchOfficialMcpUrls(): Promise<void> {
  const response = await axios.get(
    'https://api.anthropic.com/mcp-registry/v0/servers?version=latest&visibility=commercial',
    { timeout: 5000 }
  )
  // 提取所有服务器 URL 到 Set 中
  officialUrls = urls
}

export function isOfficialMcpUrl(normalizedUrl: string): boolean {
  return officialUrls?.has(normalizedUrl) ?? false
}
```

**解决问题**：识别官方认证的 MCP 服务器，可用于信任级别区分或安全审计。

### 9. Elicitation 协议

**文件**: `src/services/mcp/elicitationHandler.ts` (313行)

**解决的问题**：MCP 服务器在初始化或运行时可能需要向用户请求信息（如配置参数、确认选择）。Elicitation 是 MCP 协议的一个功能，允许服务器主动向用户发起交互式询问。

```typescript
// elicitationHandler.ts: 注册 elicitation 请求 handler
export function registerElicitationHandler(
  client: Client,
  serverName: string,
  setAppState: (f: (prevState: AppState) => AppState) => void,
): void {
  // 注册 elicitation 请求 handler
}
```

**安全设计**：初始化阶段的 elicitation 请求自动被拒绝（返回 `cancel`），防止恶意服务器在用户不知情时弹出对话框。只有连接成功后的 elicitation 才会展示给用户。

### 10. headersHelper 动态头

**文件**: `src/services/mcp/headersHelper.ts`

```typescript
export async function getMcpHeadersFromHelper(serverName, config): Promise<Record<string, string> | null> {
  if (!config.headersHelper) return null
  
  // 安全：项目/本地配置需通过工作区信任
  if (isMcpServerFromProjectOrLocalSettings(config) && !getIsNonInteractiveSession()) {
    const hasTrust = checkHasTrustDialogAccepted()
    if (!hasTrust) return null
  }
  
  // 执行 helper 脚本获取动态头
  const execResult = await execFileNoThrowWithCwd(config.headersHelper, [], {
    env: {
      ...process.env,
      CLAUDE_CODE_MCP_SERVER_NAME: serverName,
      CLAUDE_CODE_MCP_SERVER_URL: config.url,
    },
  })
  return jsonParse(execResult.stdout)
}
```

**解决问题**：某些 MCP 服务器需要动态生成的认证头（如短期 JWT）。helper 脚本类似 git credential-helper，在连接时执行获取最新头。

**安全设计**：项目级配置需要工作区信任确认，防止恶意项目自动执行脚本。

---

## 深度分析：什么设计解决了什么问题

### 设计 1：为什么提出 MCP 协议？

**问题**：在 MCP 之前，每个 AI 工具都需要：
1. 为每个外部服务编写专用适配器
2. 维护认证、错误处理、重试逻辑
3. 服务方也需要为每个 AI 产品单独适配

**不这样设计的后果**：
- Anthropic 需要为 1000 个服务写 1000 个适配器
- 每个服务方需要为 Claude、ChatGPT、Gemini 分别开发集成
- 生态碎片化，创新速度慢

**MCP 的价值**：标准化 JSON-RPC 协议层。服务方只需实现一次 MCP 服务器，即可接入所有支持 MCP 的 AI 客户端。

**代码证据**：`@modelcontextprotocol/sdk` 是独立 SDK，不依赖 Anthropic 专有代码。Claude Code 只是 MCP 的一个客户端实现。

### 设计 2：6 种传输协议各自解决什么场景？

| 传输 | 场景 | 为什么需要 |
|------|------|-----------|
| **stdio** | 本地开发工具（文件系统、git、linter） | 子进程通信，最低延迟 |
| **sse** | 实时推送服务（监控告警、CI/CD 状态） | 服务端主动推送 |
| **sse-ide** | IDE 扩展集成 | SSE 变体，无需 OAuth，IDE 内部使用 |
| **http** | 标准 REST API 服务（GitHub、Jira 等） | Streamable HTTP，MCP 2025-03-26 规范 |
| **ws** | 双向实时通信 | 低延迟双向通信 |
| **ws-ide** | IDE 扩展 WebSocket 集成 | WebSocket 变体，携带 IDE 认证头 |
| **sdk** | Claude Code 嵌入其他应用 | 进程内桥接（SdkControlTransport） |
| **InProcess** | Chrome MCP、Computer Use | 内存通道，避免子进程开销 |
| **claudeai-proxy** | 企业管理的连接器 | HTTP + OAuth 认证包装，集中管理 |

**关键洞察**：传输协议对工具层完全透明。`connectToServer` 根据 `serverRef.type` 创建不同的 Transport 实例，但上层调用 `client.callTool()` 时不关心底层传输。

### 设计 3：第三方工具如何无需修改源码即可接入？

**机制**：
1. 用户在 `.mcp.json` 中配置服务器
2. 或运行 `claude mcp add <name> <command/url>`
3. 或安装带 MCP 的插件（`plugin:name:server` 命名空间）
4. 或在 claude.ai 网页启用连接器

**代码路径**：
```text
getClaudeCodeMcpConfigs()  →  collectMcpServers()  →  connectToServer()  →  fetchToolsForClient()
     ↓                             ↓                        ↓                       ↓
  合并所有作用域配置          按批次并发连接          创建传输实例          发现工具/命令/资源
```

**关键函数**：`useManageMCPConnections.ts` 中的配置收集：
```typescript
const allConfigs = await getClaudeCodeMcpConfigs()
// 包含: 用户配置 + 项目配置 + 插件配置 + claude.ai 配置 + 动态配置
```

**插件命名空间**：
```typescript
// config.ts
// 插件服务器命名为 plugin:{pluginSource}:{originalName}
// 防止与手动配置的服务器键冲突
```

### 设计 4：OAuth 令牌缓存策略为什么重要？

**问题**：
1. OAuth 令牌过期频繁（通常 1 小时）
2. 多个服务器可能同时需要刷新
3. 并发刷新会导致重复请求和令牌失效

**解决方案**：

1. **安全存储**：平台 Keychain/Credential Manager，不存明文文件
2. **认证缓存**：`mcp-needs-auth-cache.json` 15 分钟冷却期
3. **写入序列化**：`writeChain` 防止竞争
4. **读取 memoize**：`getMcpAuthCache()` 在单次调用链中只读一次文件
5. **401 重试**：`createClaudeAiProxyFetch` 自动刷新并重试

**不这样设计的后果**：
- 30 个服务器同时 401 → 30 次刷新请求 → 令牌服务端限流 → 全部进入 needs-auth 15 分钟 → 用户看到 "30 个服务器需要认证" 的通知

### 设计 5：MCP 工具与内置工具如何统一管理？

**统一抽象**：所有工具通过 `buildTool()` 函数创建 `Tool` 类型对象

```typescript
// Tool.ts 接口（简化）
type Tool = {
  name: string
  description: () => Promise<string>
  inputSchema: ZodSchema          // 内置工具使用 Zod schema
  inputJSONSchema?: JSONSchema    // MCP 工具使用 JSON Schema
  call: (input, context) => Promise<ToolResult>
  checkPermissions: () => Promise<PermissionResult>
  isMcp?: boolean                 // 标记是否为 MCP 工具
  mcpInfo?: { serverName: string; toolName: string }
  // ...
}
```

**MCPTool 是模板**：`src/tools/MCPTool/MCPTool.ts` 通过 `buildTool()` 创建基础 MCP 工具定义（占位名称 `'mcp'`，空实现），实际工具在连接时由 `fetchToolsForClient` 动态创建并覆盖所有字段：

```typescript
// MCPTool.ts: 基础模板（所有方法都被 fetchToolsForClient 覆盖）
export const MCPTool = buildTool({
  isMcp: true,
  name: 'mcp',
  maxResultSizeChars: 100_000,
  async description() { return DESCRIPTION },
  async call() { return { data: '' } },
  // ... 其他字段
})

// client.ts fetchToolsForClient: 为每个 MCP 服务器工具创建包装器
const tools = result.tools.map(toolDef => {
  const fullyQualifiedName = buildMcpToolName(client.name, toolDef.name)
  return {
    ...MCPTool,  // 继承基础行为（UI渲染、结果截断等）
    name: skipPrefix ? toolDef.name : fullyQualifiedName,  // SDK 模式可跳过前缀
    description: async () => toolDef.description ?? '',
    prompt: async () => toolDef.description?.slice(0, MAX_MCP_DESCRIPTION_LENGTH),
    inputJSONSchema: toolDef.inputSchema,
    isMcp: true,
    call: async (args, context, _canUseTool, parentMessage, onProgress) => {
      const mcpResult = await callMCPToolWithUrlElicitationRetry(...)
      // 结果处理、截断、持久化
    },
    mcpInfo: { serverName: client.name, toolName: toolDef.name },
    isReadOnly: () => toolDef.annotations?.readOnlyHint ?? false,
    isDestructive: () => toolDef.annotations?.destructiveHint ?? false,
  }
})
```

**Agent 无感知**：Agent 看到的工具列表包含内置工具和所有 MCP 工具，调用方式完全一致。

### 设计 6：与竞品的工具扩展机制对比

| 特性 | Claude Code (MCP) | ChatGPT (Actions) | Cursor (Custom Commands) |
|------|-------------------|-------------------|-------------------------|
| **协议开放性** | 开放标准 (MCP) | 封闭 (OpenAPI Actions) | 封闭 (JSON 配置) |
| **传输灵活性** | 6 种标准 + InProcess + Proxy | HTTP only | 本地命令 |
| **认证** | OAuth 2.0 PKCE + XAA | OAuth 2.0 | API Key |
| **配置位置** | .mcp.json / CLI / 插件 | Web UI | .cursor/rules |
| **工具发现** | 自动 (connect 时) | 手动 (上传 OpenAPI) | 手动 |
| **动态更新** | 支持 (list_changed 通知) | 不支持 | 需重启 |
| **资源访问** | MCP Resources | 不支持 | 不支持 |
| **企业策略** | allowlist/denylist | 组织设置 | 无 |
| **跨应用访问** | XAA (一次登录多服务) | 不支持 | 不支持 |

**Claude Code 的差异化优势**：
1. **MCP 是开放标准**：任何 MCP 服务器即插即用，不限于 Anthropic 认证的服务
2. **传输层抽象**：同一个工具可在 stdio/HTTP/WebSocket/InProcess 上运行
3. **XAA 企业集成**：IdP 一次登录，多个 MCP 服务器自动授权
4. **Channels 权限中继**：通过 Telegram/iMessage 等渠道远程审批权限

### 设计 7：Channel 通知和权限中继

**文件**: `src/services/mcp/channelNotification.ts`（schema 定义 + gate 逻辑）, `src/services/mcp/channelPermissions.ts`（权限中继）, `src/services/mcp/useManageMCPConnections.ts`（handler 注册）

```typescript
// useManageMCPConnections.ts: Channel 消息 handler 注册
// gateChannelServer() 判断是否注册（需要服务器声明 claude/channel 能力、OAuth 认证、--channels 参数等）
client.client.setNotificationHandler(
  ChannelMessageNotificationSchema(),
  async notification => {
    const { content, meta } = notification.params
    enqueue({
      mode: 'prompt',
      value: wrapChannelMessage(client.name, content, meta),
      priority: 'next',
      origin: { kind: 'channel', server: client.name },
    })
  },
)
```

**权限中继**：当 Claude Code 需要用户审批操作时，同时通过 Channel（如 Telegram）发送审批请求：
```typescript
// 权限审批 ID：5 个小写字母（排除 'l'），25^5 ≈ 980 万空间
export function shortRequestId(toolUseID: string): string {
  let candidate = hashToId(toolUseID)
  // 避免不雅词
  for (let salt = 0; salt < 10; salt++) {
    if (!ID_AVOID_SUBSTRINGS.some(bad => candidate.includes(bad))) return candidate
    candidate = hashToId(`${toolUseID}:${salt}`)
  }
}
```

**解决问题**：用户在手机上通过 Telegram 远程审批 Claude Code 的权限请求。5 字母 ID 适合手机输入，避免不雅词防止尴尬。

---

## 与竞品对比

### MCP vs OpenAI Actions

| 维度 | MCP (Claude Code) | Actions (ChatGPT) |
|------|-------------------|-------------------|
| 标准 | 开放规范 (modelcontextprotocol.io) | OpenAPI + 扩展 |
| 开发方 | 社区驱动 | OpenAI 定义 |
| 传输 | 6 种标准 + InProcess + Proxy | HTTP only |
| 工具定义 | JSON Schema | OpenAPI paths |
| 资源 | 支持 (MCP Resources) | 不支持 |
| 提示词 | 支持 (MCP Prompts) | 不支持 |
| 采样 | 支持 (Sampling) | 不支持 |
| Elicitation | 支持（服务器主动询问用户） | 不支持 |

### MCP vs LangChain Tools

| 维度 | MCP | LangChain Tools |
|------|-----|-----------------|
| 语言 | 语言无关 (JSON-RPC) | Python/JS SDK |
| 部署 | 独立进程/服务 | 代码内定义 |
| 发现 | 自动 (tools/list) | 手动注册 |
| 认证 | 内置 OAuth | 自行实现 |
| 版本化 | MCP 规范版本 | 无标准 |

### 为什么这些对比重要？

**MCP 是协议，不是 SDK**：LangChain 工具是代码级集成，MCP 是进程/网络级集成。MCP 服务器可以用任何语言编写、独立部署、版本管理——这对企业集成遗留系统至关重要。

**Claude Code 的 MCP 实现是生产级参考**：完整处理了 OAuth、重试、并发、安全策略、Channels 等企业级需求，这是其他实现（如 LangChain 的 MCP 客户端）不具备的。

---

## 相关文档

- **MCP 规范**: https://modelcontextprotocol.io/
- **OAuth 2.0 PKCE**: RFC 7636
- **Token Exchange**: RFC 8693
- **JWT Bearer**: RFC 7523
- **OAuth 发现**: RFC 8414, RFC 9728
- **MCP SDK**: `@modelcontextprotocol/sdk`
- **源码关键文件**:
  - `src/services/mcp/client.ts` — 客户端核心 (3348 行)
  - `src/services/mcp/auth.ts` — 认证系统 (2465 行)
  - `src/services/mcp/config.ts` — 配置管理 (1578 行)
  - `src/services/mcp/useManageMCPConnections.ts` — 连接管理 Hook (1141 行)
  - `src/services/mcp/xaa.ts` — 跨应用访问 (511 行)
  - `src/services/mcp/xaaIdpLogin.ts` — XAA IdP 登录（浏览器一次弹出）
  - `src/tools/MCPTool/MCPTool.ts` — MCP 工具模板
  - `src/services/mcp/mcpStringUtils.ts` — 工具命名与解析
  - `src/services/mcp/normalization.ts` — 名称规范化
  - `src/services/mcp/headersHelper.ts` — 动态认证头
  - `src/services/mcp/officialRegistry.ts` — 官方注册表
  - `src/services/mcp/channelNotification.ts` — Channel 通知 schema + gate
  - `src/services/mcp/channelPermissions.ts` — 通道权限中继
  - `src/services/mcp/InProcessTransport.ts` — 进程内传输
  - `src/services/mcp/elicitationHandler.ts` — Elicitation 协议处理
  - `src/services/mcp/vscodeSdkMcp.ts` — VSCode SDK MCP
  - `src/services/mcp/channelAllowlist.ts` — Channel 白名单
  - `src/services/mcp/envExpansion.ts` — 环境变量展开
  - `src/services/mcp/claudeai.ts` — claude.ai 连接器配置获取

---

## 总结

Claude Code 的 MCP 系统设计展现了 **开放协议 + 生产级实现** 的强大组合：

1. **协议层**：MCP 标准化了 AI 工具交互，解除了服务方与客户端的耦合
2. **传输层**：6 种标准传输类型（stdio/sse/sse-ide/http/ws/sdk）+ 进程内传输 + claude.ai proxy，覆盖从本地进程到云端服务的全部场景
3. **认证层**：OAuth 2.0 PKCE + XAA 提供了安全且企业友好的认证体验
4. **工具层**：MCP 工具与内置工具统一抽象，Agent 无感知；MCPTool 模板 + fetchToolsForClient 动态覆盖
5. **管理层**：多作用域配置、企业策略、去重、批处理更新

**核心洞察**：MCP 不只是技术方案，更是生态战略。通过开放协议，Anthropic 让全球开发者成为 Claude Code 的"插件开发者"，而自己只需维护协议客户端——这是平台级产品的基本功。

---
