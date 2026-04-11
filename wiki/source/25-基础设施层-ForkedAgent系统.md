---
title: 25-基础设施层-ForkedAgent系统
type: source
tags: [Claude Code, Agent 分叉, 基础设施, AI Agent, 缓存优化, 状态隔离, 并行查询]
created: 2026-04-11
updated: 2026-04-11
sources: [raw/ClaudeCodeSourceDesignAnalyze/25-基础设施层-ForkedAgent系统.md]
related: [[06-核心系统-子代理系统]], [[21-基础设施层-API服务]], [[24-基础设施层-文件系统]], [[Agent 分叉机制]], [[上下文压缩]]
confidence: high
---

# 25-基础设施层-ForkedAgent系统

> 缓存安全的分支代理查询机制 —— 通过 CacheSafeParams 精确复用父级提示词缓存、状态隔离防止副作用污染，以及 contentReplacementState 克隆保证预算决策一致性，实现 98%+ 缓存命中率的后台查询能力。

## 概述

ForkedAgent 是 Claude Code 中用于在**不干扰主代理循环**的前提下执行后台查询的核心基础设施。文件路径：`src/utils/forkedAgent.ts`。

**核心使用者**：[[06-核心系统-子代理系统]]、[[09-核心系统-记忆系统]]（sessionMemory、extractMemories）、[[04-核心系统-上下文管理系统]]（compact）、promptSuggestion、speculation、autoDream、agentSummary、print (CLI post-turn)

## 核心设计

### CacheSafeParams —— 缓存安全参数

Anthropic API 的 prompt cache 以 `(system prompt, tools, model, messages prefix, thinking config)` 为 cache key。`CacheSafeParams` 精确封装了影响缓存 key 的参数集，确保 fork 与父级请求在这些字段上完全一致，仅追加新的 `promptMessages`。

```typescript
export type CacheSafeParams = {
  systemPrompt: SystemPrompt
  userContext: { [k: string]: string }
  systemContext: { [k: string]: string }
  toolUseContext: ToolUseContext
  forkContextMessages: Message[]
}
```

### lastCacheSafeParams —— 模块级单例

模块单例 `lastCacheSafeParams` 由 stopHooks 在主代理完成一轮查询后自动保存。7+ 个不同的 fork 调用点只需 `getLastCacheSafeParams()` 即可获取，无需手动组装。安全守卫：仅 `repl_main_thread` 和 `sdk` 来源的查询才保存参数。

### maxOutputTokens 的缓存陷阱

设置 `maxOutputTokens` 不仅影响 `max_tokens`，还通过 clamping 影响 `budget_tokens`，而 thinking config 是缓存 key 的一部分。在 cache-sharing fork 中设置此值会导致缓存静默失效。compact 场景明确注释 "DO NOT set maxOutputTokens here"。

### contentReplacementState 克隆

当工具返回内容过长时，content replacement 机制会将其替换为摘要预览。fork 默认克隆父级的此状态，确保对相同 tool_use_id 做出与父代理一致的替换决策，否则 wire prefix 不同会导致缓存未命中。

### createSubagentContext —— 状态隔离

**默认隔离，显式共享**：
- `setAppState: () => {}` —— 子代理不能修改父级应用状态
- `updateFileHistoryState: () => {}` —— 子代理不能创建文件历史快照
- `addNotification: undefined` —— 子代理不能向父级 UI 发通知
- `localDenialTracking: createDenialTrackingState()` —— 子代理有独立的拒绝计数器
- `abortController` —— 默认 `createChildAbortController(parent)`，父 abort 自动传播到子
- `readFileState` —— 克隆（[[24-基础设施层-文件系统]] 中的 `cloneFileStateCache`）

### runForkedAgent 查询循环

创建隔离上下文 -> 构建初始消息 -> 进入 query 循环 -> 累积 usage 指标 -> finally 块显式清理内存（`readFileState.clear()`, `initialMessages.length = 0`）。

### 缓存命中率计算

公式：`cache_read_input_tokens / (input_tokens + cache_creation_input_tokens + cache_read_input_tokens)`。98%+ 命中率意味着几乎整个系统提示词和工具集都被缓存复用。

## 解决的问题

| 问题 | 解决方案 |
|------|----------|
| Fork 导致缓存失效 | CacheSafeParams 精确封装 + lastCacheSafeParams 单例 |
| maxOutputTokens 隐性陷阱 | 文档警告 + compact 注释 + streaming fallback 分离 |
| 子代理污染父代理状态 | createSubagentContext 默认 no-op，显式共享 |
| contentReplacementState 不一致 | 默认克隆，保证预算决策一致 |
| 内存泄漏 | finally 块显式清理 readFileState 和 initialMessages |
| 父 abort 未传播到子 | createChildAbortController 自动链接 |

## 与竞品对比

Claude Code 是**唯一将缓存命中作为一等公民**的代码代理系统。ForkedAgent 同时解决了性能（98%+ 缓存命中）和安全（全面状态隔离）两个正交问题，远超 Open Code Interpreter、Cursor、GitHub Copilot 的独立 API 调用模式。

## 相关文档

- [[06-核心系统-子代理系统]] —— AgentTool 与子代理的关系
- [[24-基础设施层-文件系统]] —— cloneFileStateCache 在 fork 中的应用
- [[21-基础设施层-API服务]] —— Anthropic API prompt cache 机制
- [[Agent 分叉机制]] —— Agent 分叉的理论基础
- [[上下文压缩]] —— compact 场景使用 ForkedAgent 的原因
