---
title: Withholding 机制
type: concept
tags: [错误处理, 流式处理, Agent 架构]
created: 2026-04-10
updated: 2026-04-10
sources:
  - raw/ClaudeCodeSourceDesignAnalyze/03-ClaudeCode-核心功能模块深度分析.md
  - raw/ClaudeCodeSourceDesignAnalyze/07-ClaudeCode-设计模式和最佳实践.md
related: [[Claude Code]], [[Claude Code 源代码深度分析]], [[多层错误恢复]]
confidence: high
---

# Withholding 机制 (Withholding Mechanism)

## 定义

Withholding 机制是一种错误处理策略，将可恢复的中间错误扣留不产出给消费者，直到恢复尝试成功或确定无法恢复。

## 核心目的

**防止 SDK 消费者看到中间错误后终止会话**

在流式响应场景中，如果消费者看到可恢复的错误（如 prompt too long），可能会提前终止会话。Withholding 机制确保只产出不可恢复的错误。

## 实现方式

```typescript
let withheld = false

// 检查是否是可恢复错误
if (contextCollapse?.isWithheldPromptTooLong(message, ...)) withheld = true
if (reactiveCompact?.isWithheldPromptTooLong(message)) withheld = true
if (isWithheldMaxOutputTokens(message)) withheld = true

// 只产出不可恢复错误
if (!withheld) {
  yield yieldMessage
}
```

## 可恢复 vs 不可恢复错误

| 错误类型 | Withhold | 恢复策略 |
|---------|----------|---------|
| Prompt Too Long | ✅ | Collapse Drain → Reactive Compact |
| Max Output Tokens | ✅ | 升级到 64K → 恢复消息 |
| 模型不可用 | ✅ | 切换到 fallbackModel |
| 认证失败 | ❌ | 不可恢复，立即产出 |
| 权限错误 | ❌ | 不可恢复，立即产出 |

## 与恢复流程的配合

```text
可恢复错误发生
    │
    ▼
设置 withheld = true
    │
    ▼
尝试恢复策略
    │
    ├─ 恢复成功
    │   └─ 继续循环，不产出错误
    │
    └─ 恢复失败
        └─ 产出错误，终止循环
```

## 代码示例

### Prompt Too Long 恢复

```typescript
if (isWithheld413) {
  // 先尝试 collapse drain
  if (feature('CONTEXT_COLLAPSE') && contextCollapse) {
    const drained = contextCollapse.recoverFromOverflow(messagesForQuery, querySource)
    if (drained.committed > 0) {
      state = {
        messages: drained.messages,
        transition: { reason: 'collapse_drain_retry' },
      }
      continue  // withheld = true，不产出错误，重试
    }
  }

  // 再尝试 reactive compact
  if (reactiveCompact) {
    const compacted = await reactiveCompact.tryReactiveCompact({...})
    if (compacted) {
      state = {
        messages: postCompactMessages,
        transition: { reason: 'reactive_compact_retry' },
      }
      continue  // withheld = true，不产出错误，重试
    }
  }

  // 无法恢复 - withheld 仍为 true，但最终产出错误
  yield lastMessage
  return { reason: 'prompt_too_long' }
}
```

## 优势

| 优势 | 说明 |
|------|------|
| 用户体验 | 消费者不会因中间错误提前终止 |
| 透明度 | 最终用户看不到恢复过程 |
| 可靠性 | 确保恢复尝试完整执行 |
| 一致性 | 只产出最终状态 |

## 适用场景

- 流式 AI 响应
- Agent 系统
- 需要恢复重试的场景
- 多阶段处理管道

## 参考

- [[Claude Code 源代码深度分析]] - 错误处理
- [[多层错误恢复]] - 配合恢复流程
