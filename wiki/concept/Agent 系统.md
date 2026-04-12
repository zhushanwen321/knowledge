---
title: Agent 系统
type: concept
tags: [AI Agent, 多 Agent, 子 Agent, Agent 分叉]
created: 2026-04-10
updated: 2026-04-10
sources:
  - raw/ClaudeCodeSourceDesignAnalyze/03-ClaudeCode-核心功能模块深度分析.md
  - raw/ClaudeCodeSourceDesignAnalyze/04-ClaudeCode-细粒度功能代码匹配.md
related: [[Claude Code]], [[Claude Code 源代码深度分析]], [[任务系统]], [[Agent 分叉机制]]
confidence: high
---

# Agent 系统 (Agent System)

## 定义

Agent 系统是 AI 应用中允许主 Agent 创建和管理子 Agent 任务的架构模式，实现并行探索、任务分解和协作。

## Claude Code 的 Agent 架构

### AgentTool 核心

**文件位置**: `src/tools/AgentTool/`

AgentTool 是 Claude Code 实现**子 Agent 生成**的核心工具，允许主 Agent 创建和管理子 Agent 任务。

### Agent 定义加载

```typescript
// loadAgentsDir.ts
export type AgentDefinition = {
  name: string
  description: string
  model?: string
  permissionMode?: PermissionMode
}

export type AgentDefinitionsResult = {
  agents: AgentDefinition[]
  errors: string[]
}
```

**关键设计**：
- Agent 定义从目录动态加载
- 支持自定义模型和权限模式
- 错误隔离：单个 Agent 定义错误不影响其他 Agent

### Agent 执行上下文

```typescript
// ToolUseContext 中的 Agent 相关字段
export type ToolUseContext = {
  agentId?: AgentId              // 仅子 Agent 设置
  agentType?: string             // 子 Agent 类型名称
  messages: Message[]            // 消息历史
  abortController: AbortController
  readFileState: FileStateCache
  // ... 更多字段
}
```

## Agent 类型

| 类型 | 职责 | 执行方式 |
|------|------|----------|
| local_agent | 本地 Agent | 进程内 |
| remote_agent | 远程 Agent | 通过 Bridge |
| in_process_teammate | 进程内队友 | 进程内 |
| dream | 后台思考 | 异步 |

## Agent 执行流程

```text
AgentTool 调用
    │
    ▼
创建 Agent 任务
    │
    ├── 生成 Task ID (前缀 + 随机字符)
    ├── 初始化任务状态 (pending)
    ├── 创建 AbortController
    │
    ▼
启动 Agent 执行
    │
    ├── 状态更新: pending → running
    ├── 执行工具循环
    ├── 输出写入文件 (outputFile)
    │
    ▼
完成/失败/终止
    │
    ├── 状态更新: running → completed/failed/killed
    ├── 记录 endTime
    ├── 清理资源
    │
    ▼
返回结果给父 Agent
```

## Agent 命令

| 命令 | 职责 |
|------|------|
| `/agent` | Agent 管理 |
| `/agents` | 列出所有 Agent |

## 适用场景

- 复杂任务分解
- 并行方案探索
- 独立上下文隔离
- 后台预处理

## 参考

- [[Claude Code 源代码深度分析]] - Agent 系统
- [[任务系统]] - 任务类型定义
- [[Agent 分叉机制]] - 并行探索
