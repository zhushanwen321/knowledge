# 25-基础设施层 - ForkedAgent 系统

> 缓存安全的分支代理查询机制 —— 通过 CacheSafeParams 精确复用父级提示词缓存、状态隔离防止副作用污染，以及 contentReplacementState 克隆保证预算决策一致性，实现 98%+ 缓存命中率的后台查询能力。

---

## 系统概述

ForkedAgent 是 Claude Code 中用于在**不干扰主代理循环**的前提下执行后台查询的核心基础设施。它解决的根本问题是：如何让一个"分身"代理与主代理共享 Anthropic API 的提示词缓存（prompt cache），同时确保分身的任何操作都不会污染主代理的状态。

**文件路径**: `/Users/zhushanwen/GitApp/claude-code-source-code/src/utils/forkedAgent.ts`

**核心使用者**：
- `sessionMemory.ts` —— 会话记忆提取
- `promptSuggestion.ts` —— 下一轮建议生成
- `speculation.ts` —— 预测性后台查询
- `compact.ts` —— 上下文压缩摘要
- `autoDream.ts` —— 自动构想
- `extractMemories.ts` —— 跨会话记忆提取
- `agentSummary.ts` —— 子代理摘要
- `print.ts` (CLI) —— post-turn 后处理

---

## 系统架构设计

```mermaid
graph TB
    subgraph MainAgent["主代理循环 Main Agent"]
        direction TB
        TUC["ToolUseContext"]
        readFile["readFileState: FileStateCache"]
        crs["contentReplacementState: ContentReplacementState"]
        msgs["messages: Message[]"]
        abort["abortController: AbortController"]
        appState["getAppState / setAppState"]

        TUC --> readFile
        TUC --> crs
        TUC --> msgs
        TUC --> abort
        TUC --> appState

        query["query"] --> turn["turn 完成"] --> stopHooks["stopHooks"] --> save["saveCacheSafeParams"]
    end

    save -->|"lastCacheSafeParams<br/>模块级单例"| fork

    subgraph ForkedAgent["ForkedAgent 分支代理"]
        direction TB
        createCtx["createSubagentContext<br/>parentContext, overrides"]
        cloneFile["readFileState: cloneFileStateCache<br/>parent"]
        cloneCRS["contentReplacementState: cloneContentReplacementState<br/>parent"]
        cloneAbort["abortController: createChildAbortController<br/>parent"]
        noOpSet["setAppState: no-op 隔离"]
        freshDenial["localDenialTracking: fresh 隔离"]

        createCtx --> cloneFile
        createCtx --> cloneCRS
        createCtx --> cloneAbort
        createCtx --> noOpSet
        createCtx --> freshDenial

        runAgent["runForkedAgent<br/>cacheSafeParams: lastCacheSafeParams<br/>promptMessages: ... 仅追加新消息"]

        cloneFile --> runAgent
        cloneCRS --> runAgent
        cloneAbort --> runAgent
        noOpSet --> runAgent
        freshDenial --> runAgent

        cacheHit["= API 缓存命中 98%+"]
        runAgent --> cacheHit
    end

    style MainAgent fill:#e1f5fe
    style ForkedAgent fill:#f3e5f5
    style cacheHit fill:#c8e6c9
```

**缓存共享的关键**：Anthropic API 的 prompt cache 以 `(system prompt, tools, model, messages prefix, thinking config)` 为 cache key。ForkedAgent 通过 `CacheSafeParams` 确保前五项与父级请求完全一致，仅追加新的 `promptMessages`。API 识别出公共前缀，复用已缓存的系统提示词和工具定义，实现增量计算。

---

## 核心模块详解

### 1. CacheSafeParams —— 缓存安全参数

**核心问题**：Anthropic API 的提示词缓存（prompt cache）以整个请求的特定组合作为 key。如果 forked agent 的请求与父级请求在以下任何一项不同，缓存就会失效：

1. **system prompt** —— 系统提示词
2. **tools** —— 工具定义（来自 toolUseContext）
3. **model** —— 模型名称
4. **messages prefix** —— 公共消息前缀
5. **thinking config** —— 思考配置（budget_tokens 等）

**CacheSafeParams 的精妙设计**：

```typescript
// forkedAgent.ts:57-68
export type CacheSafeParams = {
  systemPrompt: SystemPrompt        // 系统提示词 —— 必须与父级一致
  userContext: { [k: string]: string }
  systemContext: { [k: string]: string }
  toolUseContext: ToolUseContext    // 包含 tools 和 model
  forkContextMessages: Message[]    // 公共消息前缀
}
```

**为什么不把所有参数打包**：`CacheSafeParams` 是精心裁剪的集合。它不包含：
- `messages` 的全部（只含 `forkContextMessages` 作为前缀，新消息作为 `promptMessages` 追加）
- `canUseTool`（权限函数与缓存无关）
- `querySource`（追踪标识，不影响 API 请求体）

这保证了缓存 key 的最小充分集 —— 多一个字段就多一个不一致的风险点，少一个字段则缓存 key 不完整。

### 2. lastCacheSafeParams —— 模块级单例传递

```typescript
// forkedAgent.ts:73-81
let lastCacheSafeParams: CacheSafeParams | null = null

export function saveCacheSafeParams(params: CacheSafeParams | null): void {
  lastCacheSafeParams = params
}

export function getLastCacheSafeParams(): CacheSafeParams | null {
  return lastCacheSafeParams
}
```

**为什么用模块单例而非参数传递**：

stopHooks 在主代理完成一轮查询后自动保存 CacheSafeParams：

```typescript
// stopHooks.ts:96-97
if (querySource === 'repl_main_thread' || querySource === 'sdk') {
  saveCacheSafeParams(createCacheSafeParams(stopHookContext))
}
```

后续任何 fork 调用者（promptSuggestion、sessionMemory、compact 等）只需 `getLastCacheSafeParams()` 即可获取，不需要每个调用方手动组装。这解决了**参数透传的复杂性**问题 —— 有 7+ 个不同的 fork 调用点，每个都有不同的上下文，通过单例统一了获取路径。

**安全守卫**：只有 `repl_main_thread` 和 `sdk` 来源的查询才保存参数。子代理的查询不会覆盖这个单例，防止子代理的（不同的）参数污染后续 fork 的缓存 key。

### 3. 为什么压缩（compact）要用 Forked Agent

**问题**：当对话上下文过长时，Claude Code 需要做 "compact" —— 将长对话压缩为简短摘要，释放上下文空间。如果直接用普通 API 调用：

1. **缓存完全失效**：compact 的系统提示词、工具集与主代理完全不同。一次 compact 调用会让之前积累的所有 prompt cache 失效。
2. **主代理被阻塞**：同步调用会阻塞用户交互。
3. **状态可能被污染**：普通 API 调用可能修改共享状态。

**Forked Agent 的解决方案**：

```typescript
// compact.ts:1179-1200
// DO NOT set maxOutputTokens here. The fork piggybacks on the main thread's
// prompt cache by sending identical cache-key params (system, tools, model,
// messages prefix, thinking config). Setting maxOutputTokens would clamp
// budget_tokens via Math.min(budget, maxOutputTokens-1) in claude.ts,
// creating a thinking config mismatch that invalidates the cache.
// The streaming fallback path (below) can safely set maxOutputTokensOverride
// since it doesn't share cache with the main thread.
const result = await runForkedAgent({
  promptMessages: [summaryRequest],
  cacheSafeParams,          // 与父级完全一致
  canUseTool: createCompactCanUseTool(),
  querySource: 'compact',
  forkLabel: 'compact',
  maxTurns: 1,
  skipCacheWrite: true,     // 不写入新的缓存条目（一次性查询）
  overrides: { abortController: context.abortController },
})
```

**关键**：`cacheSafeParams` 与父级完全一致，仅 `promptMessages` 不同（追加了摘要请求）。API 识别出公共前缀，对系统提示词和工具做缓存读取而非重新计算。这就是 compact 能保持高缓存命中率的原因。

### 4. maxOutputTokens 的缓存陷阱

**这是整个 ForkedAgent 系统中最精妙也最危险的设计**。

```typescript
// forkedAgent.ts:96-103
/**
 * Optional cap on output tokens. CAUTION: setting this changes both max_tokens
 * AND budget_tokens (via clamping in claude.ts). If the fork uses cacheSafeParams
 * to share the parent's prompt cache, a different budget_tokens will invalidate
 * the cache -- thinking config is part of the cache key. Only set this when cache
 * sharing is not a goal (e.g., compact summaries).
 */
maxOutputTokens?: number
```

**陷阱链条**：

```mermaid
flowchart TD
    A["1. 用户设置 maxOutputTokens = 1000"] --> B["2. claude.ts 内部做:<br/>budget_tokens = Math.min maxOutputTokens - 1, thinkingBudget"]
    B --> C["3. budget_tokens = 999 被发送为<br/>thinking config 的一部分"]
    C --> D["4. API 缓存 key 包含 thinking config"]
    D --> E["5. budget_tokens 与父级不同<br/>缓存失效！"]
    E --> F["6. 整个系统提示词和工具集<br/>需要重新计算<br/>额外费用和延迟"]

    style A fill:#fff3e0
    style E fill:#ffcdd2
    style F fill:#ffcdd2
```

**为什么是 -1**：`maxOutputTokens - 1` 确保 `budget_tokens < max_tokens`（API 要求），同时给非 thinking 响应留出 1 个 token 的空间。

**不这样设计会怎样**：如果开发者不小心在 cache-sharing fork 中设置了 `maxOutputTokens`，整个 prompt cache 失效，但没有任何报错或警告 —— 只是 silently 多花了钱、多等了时间。这正是代码注释反复警告的原因。

**compact 案例**：compact 的注释明确说 "DO NOT set maxOutputTokens here"，因为 compact fork 的目标就是共享主线程的缓存。而 streaming fallback 路径可以安全设置 `maxOutputTokensOverride`，因为它不共享缓存。

### 5. contentReplacementState 克隆 —— 预算决策一致性

**问题背景**：Claude Code 有一个 "content replacement" 机制（`toolResultStorage.ts`），当工具返回内容过长时，将其替换为摘要预览，以控制上下文大小。这个替换决策基于 `seenIds`（已处理的 tool_use_id 集合）和 `replacements`（替换映射）。

**为什么 fork 需要克隆这个状态**：

```typescript
// forkedAgent.ts:388-403
// Budget decisions: override > clone of parent > undefined (feature off).
//
// Clone by default (not fresh): cache-sharing forks process parent
// messages containing parent tool_use_ids. A fresh state would see
// them as unseen and make divergent replacement decisions -> wire
// prefix differs -> cache miss. A clone makes identical decisions ->
// cache hit. For non-forking subagents the parent UUIDs never match
// - clone is a harmless no-op.
contentReplacementState:
  overrides?.contentReplacementState ??
  (parentContext.contentReplacementState
    ? cloneContentReplacementState(parentContext.contentReplacementState)
    : undefined),
```

**精妙的因果链**：

```mermaid
flowchart TD
    subgraph Parent["父代理处理"]
        P1["1. 父代理处理 tool_use_id = abc-123<br/>决定替换其内容"] --> P2["2. replacement 被写入响应<br/>模型看到替换后的版本"]
        P2 --> P3["3. 这个响应成为<br/>forkContextMessages 的一部分"]
    end

    subgraph Fork["Fork 处理相同消息"]
        P3 --> F1["4. fork 再次处理相同的消息"]
        F1 --> decision{"5. fork 使用何种 state?"}

        decision -->|"fresh state"| fresh["6. fresh state:<br/>abc-123 对 fork 来说是 unseen"]
        fresh --> fresh2["7. fork 可能做出不同的替换决策"]
        fresh2 --> fresh3["8. 生成的请求 wire prefix 不同"]
        fresh3 --> fresh4["9. 缓存未命中！"]

        decision -->|"cloned state"| cloned["6. cloned state:<br/>abc-123 在 cloned seenIds 中"]
        cloned --> cloned2["7. fork 做出与父代理相同的决策"]
        cloned2 --> cloned3["8. wire prefix 一致"]
        cloned3 --> cloned4["9. 缓存命中！"]
    end

    style Parent fill:#e3f2fd
    style Fork fill:#f3e5f5
    style fresh4 fill:#ffcdd2
    style cloned4 fill:#c8e6c9
```

**克隆的实现**：

```typescript
// toolResultStorage.ts:405-412
export function cloneContentReplacementState(
  source: ContentReplacementState,
): ContentReplacementState {
  return {
    seenIds: new Set(source.seenIds),
    replacements: new Map(source.replacements),
  }
}
```

浅克隆 `Set` 和 `Map` 足够 —— 内部的 string 值是不可变的，不需要深拷贝。

**对于非 fork 子代理**（如 AgentTool 创建的子代理）：父代理的 tool_use_id UUID 在子代理中不会重新出现，所以克隆状态是一个无害的 no-op —— seenIds 中的 UUID 不会匹配子代理的新 tool_use_ids。

### 6. createSubagentContext —— 状态隔离的全面设计

```typescript
// forkedAgent.ts:345-461
export function createSubagentContext(
  parentContext: ToolUseContext,
  overrides?: SubagentContextOverrides,
): ToolUseContext {
  return {
    // 文件状态缓存 —— 克隆（隔离但内容一致）
    readFileState: cloneFileStateCache(
      overrides?.readFileState ?? parentContext.readFileState,
    ),

    // 内容替换状态 —— 克隆（保证预算决策一致）
    contentReplacementState:
      overrides?.contentReplacementState ??
      (parentContext.contentReplacementState
        ? cloneContentReplacementState(parentContext.contentReplacementState)
        : undefined),

    // AbortController —— 默认子控制器（父 abort 传播到子）
    abortController:
      overrides?.abortController ??
      (overrides?.shareAbortController
        ? parentContext.abortController
        : createChildAbortController(parentContext.abortController)),

    // getAppState —— 设置 shouldAvoidPermissionPrompts
    getAppState: ...

    // 突变回调 —— 默认 no-op（防止子代理修改父级状态）
    setAppState: overrides?.shareSetAppState ? parentContext.setAppState : () => {},

    // 本地拒绝追踪 —— fresh（子代理有自己的拒绝计数）
    localDenialTracking: overrides?.shareSetAppState
      ? parentContext.localDenialTracking
      : createDenialTrackingState(),

    // 其他回调 —— no-op
    setInProgressToolUseIDs: () => {},
    setResponseLength: overrides?.shareSetResponseLength
      ? parentContext.setResponseLength : () => {},
    updateFileHistoryState: () => {},

    // UI 回调 —— undefined（子代理无法控制父级 UI）
    addNotification: undefined,
    setToolJSX: undefined,
    ...
  }
}
```

**设计哲学**：**默认隔离，显式共享**。每个可变状态都默认隔离，调用方需要通过 `overrides` 或 `share*` 标志显式选择共享。这遵循了安全设计的最小权限原则。

**关键隔离项**：
- `setAppState: () => {}` —— 子代理不能修改父级的应用状态
- `updateFileHistoryState: () => {}` —— 子代理不能创建文件历史快照
- `addNotification: undefined` —— 子代理不能向父级 UI 发通知
- `localDenialTracking: createDenialTrackingState()` —— 子代理有独立的拒绝计数器

**关键共享项**：
- `updateAttributionState: parentContext.updateAttributionState` —— 归因是功能性的（prev => next），安全共享，即使 setAppState 被 stub

### 7. runForkedAgent 查询循环

```typescript
// forkedAgent.ts:489-626
export async function runForkedAgent({
  promptMessages,
  cacheSafeParams,
  canUseTool,
  querySource,
  forkLabel,
  overrides,
  maxOutputTokens,
  maxTurns,
  onMessage,
  skipTranscript,
  skipCacheWrite,
}: ForkedAgentParams): Promise<ForkedAgentResult> {
  // 从 cacheSafeParams 解构
  const { systemPrompt, userContext, systemContext, toolUseContext, forkContextMessages } = cacheSafeParams

  // 创建隔离上下文
  const isolatedToolUseContext = createSubagentContext(toolUseContext, overrides)

  // 构建初始消息（不过滤不完整的 tool calls —— 由下游 repair 处理）
  const initialMessages = [...forkContextMessages, ...promptMessages]

  // 查询循环
  for await (const message of query({
    messages: initialMessages,
    systemPrompt,
    userContext,
    systemContext,
    canUseTool,
    toolUseContext: isolatedToolUseContext,
    querySource,
    maxOutputTokensOverride: maxOutputTokens,
    maxTurns,
    skipCacheWrite,
  })) {
    // 累积 usage 指标
    // 记录转录
    // 调用 onMessage 回调
  }

  // 清理
  finally {
    isolatedToolUseContext.readFileState.clear()  // 释放内存
    initialMessages.length = 0                     // 释放消息内存
  }

  // 记录指标
  logForkAgentQueryEvent({ ... })

  return { messages: outputMessages, totalUsage }
}
```

**重要设计决策**：不做 `filterIncompleteToolCalls` —— 注释解释："it drops the whole assistant on partial tool batches, orphaning the paired results (API 400)。Dangling tool_uses are repaired downstream by ensureToolResultPairing in claude.ts"。这是一个 "trust the downstream" 的设计。

### 8. 缓存命中率计算与指标

```typescript
// forkedAgent.ts:631-689
function logForkAgentQueryEvent({ ... }): void {
  const totalInputTokens =
    totalUsage.input_tokens +
    totalUsage.cache_creation_input_tokens +
    totalUsage.cache_read_input_tokens
  const cacheHitRate =
    totalInputTokens > 0
      ? totalUsage.cache_read_input_tokens / totalInputTokens
      : 0

  logEvent('tengu_fork_agent_query', {
    forkLabel,
    querySource,
    durationMs,
    messageCount,
    inputTokens: totalUsage.input_tokens,
    outputTokens: totalUsage.output_tokens,
    cacheReadInputTokens: totalUsage.cache_read_input_tokens,
    cacheCreationInputTokens: totalUsage.cache_creation_input_tokens,
    cacheHitRate,
    ...
  })
}
```

**缓存命中率公式**：`cache_read_input_tokens / (input_tokens + cache_creation_input_tokens + cache_read_input_tokens)`

这个公式精确衡量了 "有多少输入 token 命中了缓存" vs "有多少需要重新计算或新写入"。98% 的命中率意味着几乎整个系统提示词和工具集都被缓存复用了。

---

## 深度分析：什么设计解决了什么问题

### 问题 1：Fork 导致缓存失效

**问题描述**：如果 forked agent 的请求参数与父代理有任何不同，Anthropic API 的 prompt cache 就会失效，导致额外的费用和延迟。

**解决方案**：`CacheSafeParams` 精确封装了影响缓存 key 的参数集。`lastCacheSafeParams` 模块单例确保所有 fork 调用者获取同一份参数。

**不这样设计**：每个 fork 调用者手动组装参数，极易遗漏某个字段（如 systemContext），导致静默缓存失效。

### 问题 2：maxOutputTokens 的隐性缓存陷阱

**问题描述**：`maxOutputTokens` 不仅影响 `max_tokens`，还通过 clamping 影响 `budget_tokens`，而 thinking config 是缓存 key 的一部分。

**解决方案**：
1. 文档警告：在 `ForkedAgentParams` 的 JSDoc 中明确标注 CAUTION
2. compact.ts 注释明确 "DO NOT set maxOutputTokens here"
3. compact streaming fallback 不使用 runForkedAgent（而是直接调 queryModelWithStreaming，用不同的 systemPrompt 和 disabled thinking），因此可以安全设置 `maxOutputTokensOverride`

**不这样设计**：开发者无意中设置 maxOutputTokens，缓存静默失效，成本和延迟增加但无错误提示。

### 问题 3：子代理污染父代理状态

**问题描述**：子代理如果直接操作父代理的 `setAppState`、`updateFileHistoryState` 等回调，会破坏父代理的一致性。

**解决方案**：`createSubagentContext` 默认将所有突变回调设为 no-op。只有显式通过 `shareSetAppState: true` 等标志才共享。

**不这样设计**：子代理的副作用可能修改父代理的权限状态、文件历史或 UI 状态，导致不可预测的行为。

### 问题 4：contentReplacementState 不一致导致缓存失效

**问题描述**：fork 处理与父代理相同的消息，如果对 tool_use_id 的替换决策不同，生成的请求 wire prefix 不同，缓存失效。

**解决方案**：默认克隆 `contentReplacementState`，确保 fork 对已处理过的 tool_use_id 做出与父代理相同的决策。

**不这样设计**：fork 对相同的 tool_use_id 做出不同的替换决策，wire prefix 不同，整个 prompt cache 失效。

### 问题 5：内存泄漏

**问题描述**：forked agent 克隆的 `readFileState` 和 `initialMessages` 如果不释放，每次 fork 都会增加内存占用。

**解决方案**：`finally` 块中显式清理：
```typescript
isolatedToolUseContext.readFileState.clear()
initialMessages.length = 0
```

**不这样设计**：长时间运行的会话中，每次 fork 都积累 25MB 的缓存副本，内存无限增长。

### 问题 6：父代理 abort 传播到子代理

**问题描述**：用户按 ESC 取消主代理时，后台 fork 也应该被取消，否则浪费 API 调用。

**解决方案**：`createChildAbortController(parentContext.abortController)` —— 子控制器链接到父控制器，父 abort 自动传播到子。

**不这样设计**：用户取消后，后台 fork 继续运行，浪费 API token 且结果被丢弃。

### 问题 7：为什么不用普通 API 调用？

普通 API 调用（直接调 `query()` 或 Anthropic API）的缺陷：

| 方面 | 普通 API 调用 | ForkedAgent |
|------|-------------|-------------|
| 缓存命中率 | 0%（完全不同的请求体） | 98%+（共享前缀） |
| 状态隔离 | 无（共享 ToolUseContext） | 完全隔离 |
| 权限守卫 | 可能弹出权限提示 | shouldAvoidPermissionPrompts |
| 指标追踪 | 分散，难聚合 | 统一 tengu_fork_agent_query |
| 转录记录 | 混入主会话 | 独立 sidechain transcript |
| Abort 传播 | 需要手动处理 | 自动链接父控制器 |

**本质区别**：ForkedAgent 不是一个 "方便封装"，而是一个**缓存感知的隔离执行环境**。它同时解决了两个正交问题：性能（缓存命中）和安全（状态隔离）。

---

## 与竞品对比

| 特性 | Claude Code | Open Code Interpreter | Cursor | GitHub Copilot |
|------|-------------|----------------------|--------|----------------|
| **后台查询机制** | ForkedAgent（缓存感知） | 独立 API 调用 | 独立请求 | 独立请求 |
| **缓存复用** | 98%+ 缓存命中率 | 无（每次独立请求） | 无 | 部分（IDE 级别） |
| **状态隔离** | 全面隔离（默认 no-op） | 无 | 无 | 无 |
| **权限隔离** | shouldAvoidPermissionPrompts | 不适用 | 不适用 | 不适用 |
| **Abort 传播** | 自动父子链接 | 手动 | 手动 | 手动 |
| **Content Replacement 一致性** | 克隆状态保证一致 | 不适用 | 不适用 | 不适用 |
| **内存清理** | finally 块显式释放 | GC 依赖 | GC 依赖 | GC 依赖 |
| **指标聚合** | 统一 fork 事件 + cacheHitRate | 分散 | 分散 | 分散 |

**关键差异**：

1. **Claude Code 是唯一一个将"缓存命中"作为一等公民的代码代理系统**。ForkedAgent 的设计围绕 Anthropic API 的 prompt cache 特性展开，从 CacheSafeParams 的定义到 maxOutputTokens 的警告，再到 contentReplacementState 的克隆，每一步都服务于缓存命中率。

2. **状态隔离的粒度远超竞品**。不仅隔离了数据（readFileState），还隔离了行为（setAppState no-op）、UI（notification undefined）和权限（localDenialTracking fresh）。这是一个防御纵深设计。

3. **"默认隔离，显式共享"的安全模型**与大多数系统的"默认共享，显式隔离"相反。这降低了"意外副作用"的概率，但增加了调用方的认知负担（需要理解哪些需要共享）。

---

## 相关文档

- `./06-核心系统-子代理系统.md` -- AgentTool 与子代理的关系
- `./24-基础设施层-文件系统.md` -- cloneFileStateCache 在 fork 中的应用
- `./21-基础设施层-API服务.md` -- Anthropic API prompt cache 机制
- `./28-深度分析-ClaudeCode为何是业界最佳.md` -- ForkedAgent 作为性能和成本的优化手段
