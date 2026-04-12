---
title: "21-基础设施层-API服务"
type: source
created: 2026-04-11
tags: [Claude Code, API 服务, 基础设施, AI Agent]
confidence: high
source_file: "/Users/zhushanwen/GitApp/claude-code-source-code/raw/ClaudeCodeSourceDesignAnalyze/21-基础设施层-API服务.md"
---

# 21-基础设施层-API服务

> 多提供商支持(4种) + 6种重试策略 + 缓存优化 + 用量追踪

---

## 结构化摘要

API 服务层是 Claude Code 与 LLM 后端交互的唯一通道，解决的是分布式系统在不可靠网络、多供应商基础设施、动态容量约束下的**韧性协调问题**。

### 核心架构

```text
queryModelWithStreaming() → 内部 queryModel() (~3419行核心编排器)
    ├── withRetry() (重试循环, ~822行)
    ├── getAnthropicClient() (客户端工厂)
    ├── Provider Selection (Bedrock/Vertex/Foundry/FirstParty)
    ├── Streaming Loop (Raw SSE + 看门狗 + 非流式降级)
    └── 错误分类 & 用量追踪 (20+种错误类型)
```

### 五大核心模块

1. **多提供商架构**：统一 `Anthropic` 接口 + 动态 import 懒加载 + `as unknown as Anthropic` 强制类型兼容，支持 Direct API / AWS Bedrock / Azure Foundry / GCP Vertex 四种后端，~3400 行核心逻辑零修改复用。

2. **流式调用**：直接操作 Raw SSE 流而非 SDK 的 BetaMessageStream（避免 O(n^2) partial JSON 解析）；流式空闲看门狗（90s timeout, 45s warning）解决 SDK 不覆盖流式响应体超时的问题。

3. **6种差异化重试策略**：
   - 标准指数退避（网络/5xx）
   - Retry-After 遵从（429 带 header）
   - Fast Mode 短重试（<20s 保持 fast mode）
   - Fast Mode Cooldown（>=20s 降级标准速度，10-30min 冷却）
   - 529 过载+降级（连续 3 次切换 fallback model）
   - 持久化重试（无人值守 CI/CD，6h 重置）

4. **缓存机制**：1h TTL 缓存 + 12+ 维度缓存断裂检测（system prompt hash、tool schemas hash 等）+ Sticky-on Latch 模式（beta header 一旦发送整个会话持续发送，保护 prompt cache）。

5. **错误分类**：`classifyAPIError()` 将错误分为 20+ 种类型（请求中断、容量控制、内容限制、协议错误、模型/认证、计费、平台特定等）；SSL 错误友好处理覆盖 14 种 OpenSSL 错误码。

### 关键设计决策

| 设计 | 解决问题 | 权衡 |
|------|---------|------|
| 多提供商统一抽象 | 企业客户自有云基础设施需求 | `as unknown as Anthropic` 类型不安全 |
| 6 种差异化重试 | 不同故障类型最优恢复行为不同 | 复杂度增加 |
| Fast Mode Cooldown | 避免 fast mode 配额耗尽 + 保护 prompt cache | 30min 内降级为标准速度 |
| Sticky-on Latch | beta header 切换导致缓存全部失效 | 少量请求开销换取数十万 tokens 节省 |
| 后台 529 丢弃 | thundering herd 级联故障放大 | 不可见后台请求直接放弃 |

### 竞品对比亮点

| 维度 | Claude Code | 竞品 (Cursor, Copilot CLI) |
|------|------------|--------------------------|
| 多提供商支持 | 4 种 | 通常 1 种 |
| 重试策略 | 6 种差异化 | 通常 1 种固定退避 |
| Fast Mode 降级 | Cooldown + 自动恢复 | 无 |
| 缓存断裂检测 | 12+ 维度 + diff 输出 | 无 |
| 529 过载处理 | 前台重试 + 后台丢弃 + 模型降级 | 通常无差异化 |

---

## 相关文件

- `src/services/api/client.ts` — 多提供商客户端工厂
- `src/services/api/claude.ts` — 核心流式调用 (~3419行)
- `src/services/api/withRetry.ts` — 重试策略 (~822行)
- `src/services/api/errors.ts` — 错误分类
- `src/services/api/promptCacheBreakDetection.ts` — 缓存断裂检测
- `src/services/api/errorUtils.ts` — SSL 错误处理

---

## 双链

- 关联核心系统：[[03-核心系统-Agent循环系统]]、[[05-核心系统-工具系统]]、[[07-核心系统-MCP系统]]
- 关联基础设施：[[25-基础设施层-ForkedAgent系统]]
- 关联概念：[[多层错误恢复]]、[[权限控制]]、[[上下文压缩]]
- 上级文档：[[Claude Code 源代码深度分析]]
