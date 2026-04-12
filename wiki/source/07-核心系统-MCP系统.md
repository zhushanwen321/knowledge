---
title: 07-核心系统-MCP系统
type: source
tags: [Claude Code, MCP 协议, 工具扩展, AI Agent, 核心系统]
created: 2026-04-11
updated: 2026-04-11
sources: [raw/ClaudeCodeSourceDesignAnalyze/07-核心系统-MCP系统.md]
related: [[MCP 协议]], [[05-核心系统-工具系统]], [[06-核心系统-子代理系统]], [[03-核心系统-Agent循环系统]], [[02-整体架构设计]], [[权限控制]]
confidence: high
---

# 07-核心系统-MCP系统

> 6种标准传输 + OAuth认证 + Elicitation协议 + 开放工具扩展

**原始文档**: `raw/ClaudeCodeSourceDesignAnalyze/07-核心系统-MCP系统.md`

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

```text
┌─────────────────────────────────────────────────────────────┐
│                    Agent (Claude Model)                      │
│         对 MCP 工具与内置工具无感知，统一调用                  │
├─────────────────────────────────────────────────────────────┤
│                     工具抽象层 (Tool)                         │
│   MCPTool │ ListMcpResourcesTool │ ReadMcpResourceTool      │
├─────────────────────────────────────────────────────────────┤
│                   连接管理层                                  │
│   MCPConnectionManager │ useManageMCPConnections             │
│   批量刷新 │ 指数退避重连 │ 工具/命令/资源同步                 │
├─────────────────────────────────────────────────────────────┤
│                  传输协议层 (Transport)                        │
│  Stdio │ SSE │ SSE-IDE │ HTTP │ WS │ WS-IDE │ SDK │ InProcess │
├─────────────────────────────────────────────────────────────┤
│                   认证层 (Auth)                               │
│   OAuth 2.0 PKCE │ XAA (跨应用访问) │ 令牌缓存与刷新           │
├─────────────────────────────────────────────────────────────┤
│                   配置层 (Config)                             │
│  .mcp.json │ claude-desktop.json │ 企业策略 │ Plugin MCP     │
└─────────────────────────────────────────────────────────────┘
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

---

## 核心模块详解

### 1. MCP 客户端实现 (client.ts)

**核心函数**: `connectToServer` — 使用 `lodash-es/memoize` 缓存连接，避免重复建立连接。`fetchToolsForClient`、`fetchResourcesForClient`、`fetchCommandsForClient` 则使用自定义的 `memoizeWithLRU`（带 LRU 淘汰的缓存），在服务器重连时通过 `cache.delete(name)` 主动清除。

**精妙设计**：memoize 确保同一服务器配置只建立一次连接。当连接关闭时（`onclose`），缓存通过 `clearServerCache` 清除，下次调用会重建连接。

**工具调用超时管理**:
```typescript
const DEFAULT_MCP_TOOL_TIMEOUT_MS = 100_000_000  // ~27.8 小时
```

**连接批处理**：本地 stdio 服务器并发度为 3（避免进程启动风暴），远程服务器为 20（网络 I/O 可高度并发）。

### 2. 传输协议体系

源码中定义了 **6 种标准传输类型**：`stdio | sse | sse-ide | http | ws | sdk`，外加进程内传输和 claude.ai proxy。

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

#### HTTP 传输精妙设计
- MCP Streamable HTTP 规范要求客户端在每次 POST 时声明接受 JSON 和 SSE
- 使用 `setTimeout` 而非 `AbortSignal.timeout()`，因为 Bun 运行时中后者的内存释放是延迟的（每个请求 ~2.4KB 原生内存会残留 60 秒）

#### SSE 精妙设计
SSE 是持久连接，60 秒超时会杀死它。超时仅适用于单个 API 请求，不适用于 SSE 连接本身。

#### Claude.ai Proxy 401 重试机制
30+ 个连接器会因为一个过期令牌同时 401，全部进入 15 分钟的 needs-auth 缓存。401 重试机制防止令牌过期导致的级联失败。

### 3. 连接管理与状态机

```typescript
type MCPServerConnection =
  | ConnectedMCPServer   // 已连接，工具可用
  | FailedMCPServer      // 连接失败
  | NeedsAuthMCPServer   // 需要认证（HTTP 401 触发）
  | PendingMCPServer     // 正在重连
  | DisabledMCPServer    // 用户禁用
```

**指数退避重连**：1s → 2s → 4s → 8s → 16s（上限 30s，最多 5 次）

**批处理状态更新**：16ms 窗口内的所有服务器更新合并为一次 `setAppState` 调用，避免多个服务器并发连接时的大量重渲染。

### 4. 工具命名与隔离

**MCP 工具命名格式**：`mcp__{server}__{tool}`

**为什么这样设计**：
1. **命名空间隔离**：不同服务器的同名工具不会冲突（如 `mcp__github__create_issue` 和 `mcp__jira__create_issue`）
2. **权限控制**：可以针对特定服务器或工具设置权限规则
3. **前缀替换**：服务器重连时，通过前缀批量移除旧工具、插入新工具

### 5. MCP 认证系统 (auth.ts)

#### OAuth 2.0 PKCE 流程

1. 生成 `code_verifier`（随机字符串）
2. 计算 `code_challenge = SHA256(code_verifier)`
3. 浏览器跳转到授权 URL（携带 `code_challenge`）
4. 用户授权后回调带 `code`
5. 用 `code_verifier` 交换访问令牌

**为什么用 PKCE**：Claude Code 是公共客户端（无客户端密钥），PKCE 防止授权码拦截攻击。

#### 令牌缓存与刷新

**安全存储**：使用平台安全存储（macOS Keychain / Windows Credential Manager）

**服务器键计算**：基于服务器配置的哈希（`type, url, headers`），同名但不同配置的服务器有不同凭据。

**令牌刷新策略**：
- 最大重试 5 次
- 锁文件防止并发刷新
- 非标准错误码归一化（Slack 等服务器返回 `invalid_refresh_token` 而非标准的 `invalid_grant`）

#### MCP 认证缓存

`mcp-needs-auth-cache.json` 15 分钟冷却期，标记为 `needs-auth` 的服务器不再尝试连接。写入序列化（`writeChain`）防止并发读-改-写竞争。

### 6. XAA (Cross-App Access) 跨应用访问

**技术链**：
```text
用户 IdP 登录 → id_token → RFC 8693 Token Exchange → ID-JAG → RFC 7523 JWT Bearer → MCP access_token
```

**精妙设计**：一次 IdP 登录，复用所有 XAA 配置的 MCP 服务器。

### 7. 配置管理

**多作用域配置**（按优先级）：

| 作用域 | 来源 | 说明 |
|--------|------|------|
| `enterprise` | 企业管理策略 | 最高优先级，可 block/allow 服务器 |
| `project` | 项目 .mcp.json | 项目级配置 |
| `user` | 全局配置 | 用户级配置 |
| `local` | 本地项目配置 | 本地开发配置 |
| `claudeai` | claude.ai 网页配置 | 企业管理连接器 |
| `managed` | managed 远程策略 | 企业托管配置 |
| `dynamic` | 运行时动态添加 | 插件等运行时注入 |

**服务器去重**：基于签名（命令数组或 URL）去重，手动配置优先于插件配置。

### 8. Elicitation 协议

MCP 服务器在初始化或运行时可能需要向用户请求信息。Elicitation 是 MCP 协议的一个功能，允许服务器主动向用户发起交互式询问。

**安全设计**：初始化阶段的 elicitation 请求自动被拒绝（返回 `cancel`），防止恶意服务器在用户不知情时弹出对话框。只有连接成功后的 elicitation 才会展示给用户。

### 9. headersHelper 动态头

某些 MCP 服务器需要动态生成的认证头（如短期 JWT）。helper 脚本类似 git credential-helper，在连接时执行获取最新头。

**安全设计**：项目级配置需要工作区信任确认，防止恶意项目自动执行脚本。

### 10. Channel 通知和权限中继

**权限中继**：当 Claude Code 需要用户审批操作时，同时通过 Channel（如 Telegram）发送审批请求。

**精妙设计**：权限审批 ID 使用 5 个小写字母（排除 'l'），25^5 ≈ 980 万空间，适合手机输入，避免不雅词防止尴尬。

---

## 深度设计分析

### 设计 1：为什么提出 MCP 协议？

**问题**：在 MCP 之前，每个 AI 工具都需要为每个外部服务编写专用适配器，维护认证、错误处理、重试逻辑。服务方也需要为每个 AI 产品单独适配。

**MCP 的价值**：标准化 JSON-RPC 协议层。服务方只需实现一次 MCP 服务器，即可接入所有支持 MCP 的 AI 客户端。`@modelcontextprotocol/sdk` 是独立 SDK，不依赖 Anthropic 专有代码。

### 设计 2：MCP 工具与内置工具如何统一管理？

**统一抽象**：所有工具通过 `buildTool()` 函数创建 `Tool` 类型对象。

**MCPTool 是模板**：通过 `buildTool()` 创建基础 MCP 工具定义（占位名称 `'mcp'`，空实现），实际工具在连接时由 `fetchToolsForClient` 动态创建并覆盖所有字段。

**Agent 无感知**：Agent 看到的工具列表包含内置工具和所有 MCP 工具，调用方式完全一致。这与 [[05-核心系统-工具系统]] 中描述的工具系统完美集成。

### 设计 3：与竞品的工具扩展机制对比

| 特性 | Claude Code (MCP) | ChatGPT (Actions) | Cursor (Custom Commands) |
|------|-------------------|-------------------|-------------------------|
| **协议开放性** | 开放标准 (MCP) | 封闭 (OpenAPI Actions) | 封闭 (JSON 配置) |
| **传输灵活性** | 6 种标准 + InProcess + Proxy | HTTP only | 本地命令 |
| **认证** | OAuth 2.0 PKCE + XAA | OAuth 2.0 | API Key |
| **工具发现** | 自动 (connect 时) | 手动 (上传 OpenAPI) | 手动 |
| **动态更新** | 支持 (list_changed 通知) | 不支持 | 需重启 |
| **资源访问** | MCP Resources | 不支持 | 不支持 |
| **企业策略** | allowlist/denylist | 组织设置 | 无 |
| **跨应用访问** | XAA (一次登录多服务) | 不支持 | 不支持 |

**Claude Code 的差异化优势**：
1. **MCP 是开放标准**：任何 MCP 服务器即插即用，不限于 Anthropic 认证的服务
2. **传输层抽象**：同一个工具可在 stdio/HTTP/WebSocket/InProcess 上运行
3. **XAA 企业集成**：IdP 一次登录，多个 MCP 服务器自动授权

---

## 与 MCP 协议概念页面对比

本页面是 [[MCP 协议]] 概念页面的具体源代码实现补充。[[MCP 协议]] 提供协议层面的概览，本页面提供：
- 源码级别的实现细节（3348 行的 client.ts、2465 行的 auth.ts 等）
- 6 种传输协议的精妙设计和陷阱
- 认证系统的并发安全和重试机制
- 与竞品的深度对比

---

## 关联页面

- [[MCP 协议]] — MCP 协议概念定义
- [[05-核心系统-工具系统]] — 工具系统，MCP 工具的集成目标
- [[06-核心系统-子代理系统]] — 子代理系统，可能与 MCP 工具协作
- [[03-核心系统-Agent循环系统]] — Agent 循环，调用 MCP 工具
- [[02-整体架构设计]] — 整体架构设计
- [[权限控制]] — 权限控制，MCP 工具的权限管理
