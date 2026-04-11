# 21-基础设施层-API服务

> 多提供商支持(4种) + 6种重试策略 + 缓存优化 + 用量追踪

---

## 系统概述

API 服务层是整个系统与 LLM 后端交互的唯一通道。它解决的不是简单的"发请求-收响应"问题，而是一个分布式系统在不可靠网络、多供应商基础设施、动态容量约束下的**韧性协调问题**。

**核心设计目标**：
1. 供应商无关性：同一份代码运行在 Direct API、AWS Bedrock、Azure Foundry、GCP Vertex 四种后端上
2. 故障自愈：通过 6 种差异化重试策略自动应对不同类型的故障
3. 成本透明：实时追踪用量和美元成本，支持多模型混合计费
4. 缓存优化：通过 prompt caching 减少重复计算（缓存断裂检测跟踪 12+ 维度）

---

## 系统架构设计

```mermaid
graph TD
    A["queryModelWithStreaming()"] --> B["queryModel() ~3419行核心编排器"]
    B --> C["withRetry() 重试循环 ~822行"]
    C --> D["getAnthropicClient() 客户端工厂"]
    D --> E{"Provider Selection"}

    E -->|"Bedrock"| F1["AnthropicBedrock<br/>AWS凭证"]
    E -->|"Vertex"| F2["AnthropicVertex<br/>GoogleAuth"]
    E -->|"Foundry"| F3["AnthropicFoundry<br/>Azure AD"]
    E -->|"FirstParty"| F4["Anthropic Direct<br/>API Key"]

    F1 --> G["统一 Anthropic 接口<br/>as unknown as Anthropic"]
    F2 --> G
    F3 --> G
    F4 --> G

    G --> H["Streaming Loop"]
    H --> H1["Raw SSE 流式解析"]
    H --> H2["流式空闲看门狗<br/>90s timeout / 45s warning"]
    H --> H3["非流式降级<br/>streaming → non-streaming"]

    H --> I["错误分类 & 用量追踪"]
    I --> I1["classifyAPIError<br/>20+种错误类型"]
    I --> I2["多模型定价"]
    I --> I3["配额状态提取"]

    style A fill:#e1f5fe
    style B fill:#e1f5fe
    style C fill:#fff3e0
    style D fill:#f3e5f5
    style E fill:#f3e5f5
    style G fill:#e8f5e9
    style H fill:#fff3e0
    style I fill:#ffebee
```

---

## 核心模块详解

### 模块1: 多提供商架构

**文件**: `src/services/api/client.ts`, `claude.ts`

```typescript
// 动态 import() 懒加载，不使用的 SDK 不会被打包
if (isEnvTruthy(process.env.CLAUDE_CODE_USE_BEDROCK)) {
  const { AnthropicBedrock } = await import('@anthropic-ai/bedrock-sdk')
  // we have always been lying about the return type - this doesn't support batching or models
  return new AnthropicBedrock(bedrockArgs) as unknown as Anthropic
}
// Foundry / Vertex 同理（均使用 as unknown as Anthropic 强制类型兼容）...
// 默认 Direct API（无需类型转换）
return new Anthropic(clientConfig)
```

**精妙之处**：
- 所有提供商都返回统一的 `Anthropic` 接口类型（`as unknown as Anthropic` 强制转换）
- 上游代码无需感知差异
- 每种提供商认证方式完全不同：Bedrock 用 AWS 凭证、Foundry 用 Azure AD、Vertex 用 GoogleAuth

### 模块2: 流式调用实现

**核心流式循环** (`claude.ts` 中私有 `queryModel()` 函数，通过公开的 `queryModelWithStreaming()` 导出)：
- 直接操作 Raw SSE 流而非 SDK 的 `BetaMessageStream`
- 避免 O(n^2) partial JSON 解析问题（源码注释：BetaMessageStream 对每个 input_json_delta 调用 partialParse()，但 Claude Code 自行处理 tool input 累积）

**流式空闲看门狗**：
```typescript
// 超时可通过环境变量覆盖，默认 90s
const STREAM_IDLE_TIMEOUT_MS =
  parseInt(process.env.CLAUDE_STREAM_IDLE_TIMEOUT_MS || '', 10) || 90_000
const STREAM_IDLE_WARNING_MS = STREAM_IDLE_TIMEOUT_MS / 2  // 警告 = 超时的一半
```

**解决的问题**: SDK 的 `request timeout` 只覆盖初始 `fetch()` 而不覆盖流式响应体——没有看门狗，静默断开的连接会让会话无限挂起。

### 模块3: 6种重试策略

**文件**: `src/services/api/withRetry.ts` (~822行)

| 策略 | 触发条件 | 行为 | 解决什么问题 |
|------|---------|------|-------------|
| 标准指数退避 | 网络错误、5xx | 500ms * 2^(attempt-1) + jitter(0~25%)，上限32s | 瞬时网络抖动 |
| Retry-After遵从 | 429带header | 直接使用header值 | 服务器明确告知等待时间 |
| Fast Mode短重试 | Fast Mode 429/529, retry-after < 20s | sleep后保持fast mode重试 | 保护prompt cache |
| Fast Mode Cooldown | Fast Mode 429/529, retry-after >= 20s | cooldown 10-30分钟（MIN_COOLDOWN_MS=10min, DEFAULT_HOLD=30min），降级标准速度 | 避免缓存污染 |
| 529过载+降级 | 连续3次529 | 触发FallbackTriggeredError，切换fallback model | API容量耗尽的逃生 |
| 持久化重试 | feature('UNATTENDED_RETRY') + CLAUDE_CODE_UNATTENDED_RETRY=1 | 退避上限5分钟，6小时重置，30s心跳 | CI/CD无人值守（ant-only） |

### 模块4: 缓存机制

**Prompt Caching**：
1. **1h TTL 缓存**: 根据 GrowthBook 配置和 querySource 决定是否使用 1 小时 TTL
2. **缓存断裂检测** (`promptCacheBreakDetection.ts`): 两阶段检测——Phase 1 (`recordPromptState`) 记录 12+ 维度的状态快照（system prompt hash、tool schemas hash、cache control hash、model、fastMode、betas、autoMode、overage、effort、extraBody 等），Phase 2 (`checkResponseForCacheBreak`) 对比 `cache_read_input_tokens` 变化并结合 PendingChanges 解释断裂原因
3. **Sticky-on Latch**: beta header 一旦发送，整个会话持续发送，避免中途切换破坏服务器端缓存

```typescript
// 仅 firstParty + repl_main_thread 触发 latch
let cacheEditingHeaderLatched = getCacheEditingHeaderLatched() === true
if (feature('CACHED_MICROCOMPACT')) {
  if (
    !cacheEditingHeaderLatched &&
    cachedMCEnabled &&
    getAPIProvider() === 'firstParty' &&
    options.querySource === 'repl_main_thread'
  ) {
    cacheEditingHeaderLatched = true
    setCacheEditingHeaderLatched(true)  // 一旦置位，整个会话不变
  }
}
```

### 模块5: 错误分类

`classifyAPIError()` (位于 `errors.ts`) 将错误分为 **20+ 种类型**：
- **请求中断**: aborted, api_timeout
- **容量控制**: repeated_529, capacity_off_switch, rate_limit, server_overload
- **内容限制**: prompt_too_long, pdf_too_large, pdf_password_protected, image_too_large
- **协议错误**: tool_use_mismatch, unexpected_tool_result, duplicate_tool_use_id
- **模型/认证**: invalid_model, invalid_api_key, token_revoked, oauth_org_not_allowed, auth_error
- **计费**: credit_balance_low
- **平台特定**: bedrock_model_access (Bedrock 模型访问错误)
- **兜底**: server_error (5xx), client_error (4xx), ssl_cert_error, connection_error

**SSL 错误友好处理** (位于 `errorUtils.ts`)：
```typescript
// 企业 TLS 拦截检测 + 修复建议（覆盖 14 种 OpenSSL 错误码）
case 'UNABLE_TO_VERIFY_LEAF_SIGNATURE':
  return 'Unable to connect to API: SSL certificate verification failed. Check your proxy or corporate SSL certificates'
case 'DEPTH_ZERO_SELF_SIGNED_CERT':
  return 'Unable to connect to API: Self-signed certificate detected. Check your proxy or corporate SSL certificates'
```

---

## 深度分析：什么设计解决了什么问题

### 设计1: 多提供商统一抽象

**问题**: 企业客户要求用自己的云基础设施运行 Claude，但各云认证方式、SDK接口、错误格式完全不同。

**方案**: `Anthropic` 统一接口 + 动态 import 懒加载 + 强制类型兼容。

**为什么不这样设计会失败**: 如果为每个提供商写独立调用路径，新增提供商需要修改所有调用点。统一抽象使得 `queryModel()` 完全不知道自己在和谁对话。

**代价**: `as unknown as Anthropic` 是类型不安全操作——如果某个 SDK 的 API 签名变化，编译器无法发现。

**价值**: ~3400 行的核心编排逻辑在 4 个提供商间零修改复用。

### 设计2: 6种差异化重试策略

**问题**: 不同类型的故障需要不同的恢复策略。429 速率限制、500 服务器错误、网络超时的最优恢复行为完全不同。

**为什么不统一用一种**：
- 统一指数退避：对 429 速率限制来说太激进
- 统一遵从 retry-after：对瞬时网络抖动来说太慢
- 不区分前台/后台：后台请求重试会在级联故障时放大 3-10x 流量

**价值**: 在 API 容量级联故障时，系统能优雅降级而不是雪崩。

### 设计3: Fast Mode Cooldown

**问题**: Fast Mode（Opus 4.6 加速）有独立的速率限制桶。当 fast mode 被限流时，继续重试会更快耗尽配额并破坏 prompt cache（fast mode 和标准模式使用不同的缓存键）。

**方案**: 短重试 (<20s) 保持 fast mode；长重试 (>=20s) 进入 10-30 分钟 cooldown，降级到标准速度。

**精妙之处**：
1. 避免在容量故障时把 fast mode 配额快速耗尽
2. 保护 prompt cache——同一模型名重试可以命中缓存
3. 给用户一个"恢复窗口"——30 分钟后自动恢复 fast mode

### 设计4: Sticky-on Latch 模式

**问题**: 如果 beta header 在会话中途被切换，服务器端的 prompt cache 会全部失效（~50-70K tokens）。

**方案**: 每个动态 beta header 一旦首次发送，整个会话持续发送。

**权衡**: 即使后续请求不需要某个 header，也会携带它——额外的请求开销（每个 header 几个字节）换取缓存稳定性（数十万 tokens 的节省）。

### 设计5: 后台请求 529 丢弃

```typescript
const FOREGROUND_529_RETRY_SOURCES = new Set<QuerySource>([
  'repl_main_thread',
  'repl_main_thread:outputStyle:custom',
  'repl_main_thread:outputStyle:Explanatory',
  'repl_main_thread:outputStyle:Learning',
  'sdk',
  'agent:custom',
  'agent:default',
  'agent:builtin',
  'compact',
  'hook_agent',
  'hook_prompt',
  'verification_agent',
  'side_question',
  'auto_mode',
  // bash_classifier: ant-only, feature-gate so string tree-shakes from external builds
  ...(feature('BASH_CLASSIFIER') ? (['bash_classifier'] as const) : []),
])

// 后台 source 立即放弃——级联故障时每次重试都是 3-10x 网关放大
if (is529Error(error) && !shouldRetry529(options.querySource)) {
  logEvent('tengu_api_529_background_dropped', { query_source: options.querySource })
  throw new CannotRetryError(error, retryContext)
}
```

**解决的问题**: 后台请求（session title、prompt suggestion、classifier）对用户不可见，重试只会浪费 API 配额。这是典型的 thundering herd 问题。

---

## 与竞品对比

| 维度 | Claude Code | 竞品 (Cursor, Copilot CLI) |
|------|------------|--------------------------|
| 多提供商支持 | 4种 (Direct/Bedrock/Vertex/Foundry) | 通常1种（自有API） |
| 重试策略数量 | 6种差异化策略 | 通常1种（固定指数退避） |
| Fast Mode降级 | Cooldown + 自动恢复 | 无 |
| 流式看门狗 | 90s idle timeout + 45s warning | 通常依赖SDK默认超时 |
| 非流式降级 | streaming → non-streaming 自动 fallback | 通常不支持 |
| 缓存断裂检测 | 12+维度 + diff输出 | 无 |
| 529过载处理 | 前台重试 + 后台丢弃 + 模型降级 | 通常无差异化 |
| SSL错误友好 | 企业TLS拦截检测 + 修复建议 | 通常原始错误信息 |

Claude Code 的 API 层是为**生产级可靠性**设计的——它假设网络会失败、API 会过载、企业代理会拦截 TLS、用户的会话会挂起数小时。竞品的 API 层通常假设"一切正常"的乐观路径。

---

## 相关文档

- [03-核心系统-Agent循环系统.md](./03-核心系统-Agent循环系统.md)
- [25-基础设施层-ForkedAgent系统.md](./25-基础设施层-ForkedAgent系统.md)
- [07-核心系统-MCP系统.md](./07-核心系统-MCP系统.md)
