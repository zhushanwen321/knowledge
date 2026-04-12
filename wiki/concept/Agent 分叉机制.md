---
title: Agent 分叉机制
type: concept
tags: [Agent, 分叉, 并行探索, 状态克隆]
created: 2026-04-10
updated: 2026-04-10
sources:
  - raw/ClaudeCodeSourceDesignAnalyze/03-ClaudeCode-核心功能模块深度分析.md
related: [[Claude Code]], [[Claude Code 源代码深度分析]], [[Agent 系统]]
confidence: high
---

# Agent 分叉机制 (Agent Forking)

## 定义

Agent 分叉机制允许克隆当前 Agent 状态，创建独立的执行分支，支持并行探索不同方案。

## ForkTool 实现

**文件位置**: `src/tools/ForkTool/`

ForkTool 实现了 Agent 分叉：
- 克隆当前 Agent 状态
- 创建独立的执行分支
- 支持并行探索不同方案

## 分叉策略

```text
原始 Agent (Turn N)
    ├─ Fork 1: 方案 A 探索
    │    └─ 独立消息历史
    │    └─ 独立工具执行
    │
    └─ Fork 2: 方案 B 探索
         └─ 独立消息历史
         └─ 独立工具执行
```

## 分叉流程

```text
触发 ForkTool
    │
    ▼
克隆当前状态
    ├── 消息历史
    ├── 工具上下文
    ├── 文件缓存
    └─ 配置
    │
    ▼
创建新 Agent 实例
    ├── 生成新 Task ID
    ├── 初始化独立消息历史
    └─ 设置独立 AbortController
    │
    ▼
并行执行
    ├── 各自独立的工具调用
    └─ 各自独立的状态更新
    │
    ▼
结果返回
    ├── 方案 A 结果
    └─ 方案 B 结果
```

## 分叉 vs 子 Agent

| 特性 | 分叉 (Fork) | 子 Agent |
|------|------------|---------|
| 状态来源 | 克隆父 Agent | 新建 |
| 消息历史 | 继承 | 独立 |
| 执行上下文 | 独立 | 独立 |
| 用途 | 并行探索 | 任务委托 |

## 适用场景

- 多方案并行探索
- A/B 测试
- 回退分支
- 风险评估

## 参考

- [[Claude Code 源代码深度分析]] - Agent 分叉
- [[Agent 系统]] - 基础概念
