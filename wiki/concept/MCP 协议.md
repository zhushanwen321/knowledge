---
title: MCP 协议
type: concept
tags: [MCP, Model Context Protocol, 工具集成, 扩展性]
created: 2026-04-10
updated: 2026-04-10
sources:
  - raw/ClaudeCodeSourceDesignAnalyze/02-ClaudeCode-功能模块分组.md
  - raw/ClaudeCodeSourceDesignAnalyze/05-ClaudeCode-辅助功能模块分析.md
related: [[Claude Code]], [[Claude Code 源代码深度分析]]
confidence: high
---

# MCP 协议 (Model Context Protocol)

## 定义

MCP（Model Context Protocol）是一种标准化协议，用于 AI 模型与外部工具和服务的集成。它定义了模型如何发现、调用和管理外部工具。

## Claude Code 中的 MCP 实现

### 支持的传输方式（6 种）

| 传输方式 | 说明 |
|---------|------|
| stdio | 标准输入输出 |
| SSE | Server-Sent Events |
| HTTP | HTTP 传输 |
| WebSocket | WebSocket 连接 |
| SDK | Claude Agent SDK |
| Claude.ai Proxy | Claude.ai 代理 |

### MCP 架构

```text
┌─────────────────────────────────────────┐
│  Claude Code                            │
│  ┌───────────────────────────────────┐  │
│  │  MCP Client (services/mcp/)       │  │
│  │  ├─ 连接管理 (client.ts)          │  │
│  │  ├─ 配置管理 (config.ts)          │  │
│  │  └─ 认证 (auth.ts)                │  │
│  └───────────────┬───────────────────┘  │
└──────────────────┼──────────────────────┘
                   │
    ┌──────────────┼──────────────┐
    ▼              ▼              ▼
┌────────┐   ┌────────┐   ┌────────┐
│ MCP    │   │ MCP    │   │ MCP    │
│ Server │   │ Server │   │ Server │
│ (stdio)│   │ (SSE)  │   │ (HTTP) │
└────────┘   └────────┘   └────────┘
```

### MCP 配置层级

**优先级**：用户级 > 项目级 > 企业级（远程管理）

**配置位置**：
- 用户级：`~/.claude/mcp.json`
- 项目级：`.claude/mcp.json`
- 企业级：远程管理

### MCP 认证

**流程**：OAuth 2.0 PKCE 流程

**关键组件**：
- 令牌缓存（15 分钟 TTL）
- ClaudeAuthProvider 支持 step-up 检测
- 自动刷新

### MCP 服务器审批

新服务器连接需用户审批，显示：
- 服务器名称
- 请求工具
- 权限范围
- 风险评级

## MCP 工具

Claude Code 提供 2 个 MCP 相关工具：

| 工具 | 职责 |
|------|------|
| MCPTool | MCP 服务器工具包装 |
| MCPServerTool | MCP 服务器管理 |

## MCP 管理命令

| 命令 | 职责 |
|------|------|
| `/mcp` | MCP 服务器管理 |
| `/mcp add` | 添加 MCP 服务器 |
| `/mcp remove` | 移除 MCP 服务器 |

## MCP 服务

**文件**: `services/mcp/client.ts`

**核心功能**：
- 连接管理
- 多传输支持
- 错误处理
- 生命周期管理

## 适用场景

- 外部工具集成
- 服务扩展
- 跨模型工具共享
- 插件系统

## 参考

- [[Claude Code 源代码深度分析]] - MCP 集成
- [[Claude Code]] - 实体页面
