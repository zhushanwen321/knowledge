# Claude Code 源代码深度分析 - 步骤3：核心功能模块深度分析

> **分析日期**: 2026年4月10日
> **分析版本**: Claude Code v2.1.88

---

## 1. Agent 系统深度分析

### 1.1 Agent 工具核心

**文件位置**: `src/tools/AgentTool/`

AgentTool 是 Claude Code 实现**子 Agent 生成**的核心工具，允许主 Agent 创建和管理子 Agent 任务。

#### 1.1.1 Agent 定义加载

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

#### 1.1.2 Agent 执行上下文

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

#### 1.1.3 Agent 分叉机制

**ForkTool** (`src/tools/ForkTool/`) 实现了 Agent 分叉：
- 克隆当前 Agent 状态
- 创建独立的执行分支
- 支持并行探索不同方案

**分叉策略**：
```
原始 Agent (Turn N)
    ├─ Fork 1: 方案 A 探索
    │    └─ 独立消息历史
    │    └─ 独立工具执行
    │
    └─ Fork 2: 方案 B 探索
         └─ 独立消息历史
         └─ 独立工具执行
```

### 1.2 Agent 任务系统

**任务类型** (`src/Task.ts`)：

| 任务类型 | 前缀 | 职责 | 执行方式 |
|---------|------|------|----------|
| `local_agent` | `a` | 本地 Agent | 进程内 |
| `remote_agent` | `r` | 远程 Agent | 通过 Bridge |
| `in_process_teammate` | `t` | 进程内队友 | 进程内 |
| `dream` | `d` | 后台思考 | 异步 |

#### 1.2.1 LocalAgentTask 实现

**目录**: `tasks/LocalAgentTask/`

**执行流程**：
```
AgentTool 调用
    │
    ▼
创建 LocalAgentTask
    │
    ├── 生成 Task ID (前缀 'a' + 8 字符随机)
    ├── 初始化 Task 状态 (pending)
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

#### 1.2.2 RemoteAgentTask 实现

**目录**: `tasks/RemoteAgentTask/`

**通过 Bridge 执行**：
```
本地请求 → Bridge → 远程会话 → 执行 → 返回结果
              ↑
              └─ sessionRunner.ts (进程生成)
              └─ bridgeMessaging.ts (消息中继)
```

### 1.3 多 Agent 协调

#### 1.3.1 进程内队友 (InProcessTeammateTask)

**目录**: `tasks/InProcessTeammateTask/`

**特点**：
- 同一进程内执行
- 共享部分状态
- 低开销协调
- Transcript 对用户可见

#### 1.3.2 DreamTask (后台思考)

**目录**: `tasks/DreamTask/`

**用途**：
- 后台预处理任务
- 不阻塞用户交互
- 异步执行
- 结果可选

---

## 2. 工具调用系统深度分析

### 2.1 工具接口设计

**核心文件**: `src/Tool.ts`

#### 2.1.1 工具泛型接口

```typescript
export type Tool<
  Input extends AnyObject = AnyObject,
  Output = unknown,
  P extends ToolProgressData = ToolProgressData,
> = {
  // ===== 生命周期方法 =====
  call(
    args: z.infer<Input>,
    context: ToolUseContext,
    canUseTool: CanUseToolFn,
    parentMessage: AssistantMessage,
    onProgress?: ToolCallProgress<P>,
  ): Promise<ToolResult<Output>>
  
  validateInput?(
    input: z.infer<Input>,
    context: ToolUseContext,
  ): Promise<ValidationResult>
  
  checkPermissions(
    input: z.infer<Input>,
    context: ToolUseContext,
  ): Promise<PermissionResult>
  
  // ===== 能力标识 =====
  isConcurrencySafe(input: z.infer<Input>): boolean
  isEnabled(): boolean
  isReadOnly(input: z.infer<Input>): boolean
  isDestructive?(input: z.infer<Input>): boolean
  interruptBehavior?(): 'cancel' | 'block'
  
  // ===== AI 面向 =====
  prompt(options): Promise<string>
  description(input, options): Promise<string>
  toAutoClassifierInput(input): unknown
  
  // ===== UI 渲染 =====
  renderToolUseMessage(input, options): React.ReactNode
  renderToolResultMessage?(content, options): React.ReactNode
  renderToolUseProgressMessage?(progress, options): React.ReactNode
  
  // ===== 高级特性 =====
  searchHint?: string              // 工具搜索关键词
  shouldDefer?: boolean            // 延迟加载 (ToolSearch)
  alwaysLoad?: boolean             // 永不延迟
  strict?: boolean                 // 严格模式
  backfillObservableInput?()       // 反向填充可观察输入
  preparePermissionMatcher?()      // 准备权限匹配器
}
```

**设计亮点**：
1. **泛型类型安全**：通过 Zod schema 实现输入输出类型推导
2. **可选方法**：只在需要时实现，避免样板代码
3. **关注点分离**：生命周期、能力、渲染、AI 面向清晰分离
4. **扩展点丰富**：hook、权限、渲染、进度等

### 2.2 工具执行引擎

#### 2.2.1 StreamingToolExecutor

**文件**: `src/services/tools/StreamingToolExecutor.ts` (531 行)

**核心职责**：
- 流式工具执行
- 并发控制
- 结果排序保持

**关键数据结构**：
```typescript
type TrackedTool = {
  id: string
  block: ToolUseBlock
  assistantMessage: AssistantMessage
  status: 'queued' | 'executing' | 'completed' | 'yielded'
  isConcurrencySafe: boolean
  promise?: Promise<void>
  results?: Message[]
  pendingProgress: Message[]          // 进度消息缓冲
  contextModifiers?: Array<...>       // 上下文修改器
}
```

**并发控制策略**：
```typescript
class StreamingToolExecutor {
  private tools: TrackedTool[] = []
  private siblingAbortController: AbortController  // Bash 错误时级联取消
  
  addTool(block, assistantMessage): void {
    // 1. 查找工具定义
    // 2. 创建 TrackedTool
    // 3. 检查并发条件
    // 4. 立即执行或排队
  }
  
  // 获取已完成的结果 (非阻塞)
  getCompletedResults(): MessageUpdate[]
  
  // 获取剩余结果 (异步，包含进度)
  async *getRemainingResults(): AsyncGenerator<MessageUpdate>
}
```

**执行规则**：
1. **并发安全工具**：可以与其他并发安全工具并行执行
2. **非并发安全工具**：必须独占执行 (exclusive access)
3. **Bash 错误级联**：Bash 工具错误时，兄弟进程立即终止
4. **结果顺序保持**：结果按照工具接收顺序产出

#### 2.2.2 工具编排 (toolOrchestration)

**文件**: `src/services/tools/toolOrchestration.ts`

**核心函数**: `runTools()`

```typescript
async function* runTools(
  toolUseBlocks: ToolUseBlock[],
  assistantMessages: AssistantMessage[],
  canUseTool: CanUseToolFn,
  toolUseContext: ToolUseContext,
): AsyncGenerator<ToolUpdate> {
  // 1. 分区：并发安全 vs 串行
  // 2. 并发执行并发安全工具
  // 3. 串行执行非并发安全工具
  // 4. 产出结果
}
```

### 2.3 工具权限检查流程

**5 层权限防线**：

```
┌────────────────────────────────────────────────────────────┐
│ 工具权限检查流程                                             │
├────────────────────────────────────────────────────────────┤
│                                                            │
│  1. validateInput() ── 工具级输入验证                       │
│       ↓ (失败则拒绝)                                         │
│                                                            │
│  2. checkPermissions() ── 工具级权限检查                    │
│       ↓ (工具特定逻辑)                                       │
│                                                            │
│  3. Hook 检查 ── PreToolUse/PostToolUse 钩子                │
│       ↓ (规则匹配)                                          │
│                                                            │
│  4. 权限模式检查 ── yolo/auto/default                       │
│       ↓ (模式决策)                                          │
│                                                            │
│  5. 分类器 + UI 对话框 ── 用户决策                          │
│       ↓ (最终确认)                                          │
│                                                            │
│  执行工具                                                   │
│                                                            │
└────────────────────────────────────────────────────────────┘
```

#### 2.3.1 Bash 工具安全检查

**特殊处理**：
- AST 解析命令结构
- 危险命令检测 (`rm -rf /`, `sudo` 等)
- 命令分类 (只读/写/破坏性)
- 环境变量检查

---

## 3. 上下文管理系统深度分析

### 3.1 四层压缩策略

#### 3.1.1 History Snip (历史裁剪)

**特性门控**: `HISTORY_SNIP`

**功能**：
- 移除旧消息标记
- 减少内存中的消息数组
- 基于 token 计数触发

**流程**：
```typescript
if (feature('HISTORY_SNIP')) {
  const snipResult = snipModule!.snipCompactIfNeeded(messagesForQuery)
  messagesForQuery = snipResult.messages
  snipTokensFreed = snipResult.tokensFreed
  if (snipResult.boundaryMessage) {
    yield snipResult.boundaryMessage
  }
}
```

#### 3.1.2 Microcompact (微压缩)

**文件**: `src/services/compact/microCompact.ts`

**特点**：
- 轻量级压缩
- 支持缓存编辑 (CACHED_MICROCOMPACT)
- 不阻塞主循环

**流程**：
```typescript
const microcompactResult = await deps.microcompact(
  messagesForQuery, 
  toolUseContext, 
  querySource
)
messagesForQuery = microcompactResult.messages
```

#### 3.1.3 Context Collapse (上下文折叠)

**特性门控**: `CONTEXT_COLLAPSE`

**文件**: `src/services/contextCollapse/index.ts`

**功能**：
- 将多轮对话折叠为摘要
- 摘要存储在独立 store 中
- 跨 turn 持久化

**流程**：
```typescript
if (feature('CONTEXT_COLLAPSE') && contextCollapse) {
  const collapseResult = await contextCollapse.applyCollapsesIfNeeded(
    messagesForQuery, 
    toolUseContext, 
    querySource
  )
  messagesForQuery = collapseResult.messages
}
```

#### 3.1.4 Auto Compact (自动压缩)

**文件**: `src/services/compact/autoCompact.ts` (352 行)

**触发条件**：
```typescript
const AUTOCOMPACT_BUFFER_TOKENS = 13_000
const MAX_CONSECUTIVE_AUTOCOMPACT_FAILURES = 3

function getAutoCompactThreshold(model: string): number {
  const effectiveContextWindow = getEffectiveContextWindowSize(model)
  return effectiveContextWindow - AUTOCOMPACT_BUFFER_TOKENS
}
```

**关键设计**：
- 保留 13K token 缓冲区
- 最多 3 次连续失败 (熔断器)
- 调用 forked agent 生成摘要

**压缩流程**：
```
检查 token 使用
    │
    ├─ 低于阈值 ──→ 跳过压缩
    │
    └─ 超过阈值
         │
         ▼
    调用 compactConversation()
         │
         ├── 创建 forked agent
         ├── 生成对话摘要
         ├── 保留最近上下文
         │
         ▼
    返回压缩结果
         │
         ├── compactionResult
         ├── 新消息数组
         └─ 使用量统计
```

**错误处理**：
```typescript
// 连续失败保护
if (consecutiveFailures >= MAX_CONSECUTIVE_AUTOCOMPACT_FAILURES) {
  // 停止重试，避免浪费 API 调用
  return { compactionResult: null, consecutiveFailures }
}
```

### 3.2 消息生命周期

#### 3.2.1 消息类型系统

**文件**: `src/types/message.ts`

**消息类型**：
```typescript
export type Message =
  | UserMessage           // 用户消息
  | AssistantMessage      // 助手消息
  | SystemMessage         // 系统消息
  | ProgressMessage       // 进度消息
  | AttachmentMessage     // 附件消息
  | ToolUseSummaryMessage // 工具使用摘要
  | TombstoneMessage      // 删除标记
```

#### 3.2.2 紧凑边界机制

**目的**：
- 管理长对话的内存使用
- 只发送最近的消息给 API
- 支持 GC 回收旧消息

**实现**：
```typescript
function getMessagesAfterCompactBoundary(messages: Message[]): Message[] {
  // 找到最后一个压缩边界消息
  // 返回边界后的消息
  // 避免将完整历史发送给 API
}
```

**转录记录策略**：
```typescript
// QueryEngine.ts
if (message.type === 'assistant') {
  void recordTranscript(messages)  // fire-and-forget
} else {
  await recordTranscript(messages)  // 等待写入
}
```

### 3.3 错误恢复机制

#### 3.3.1 Prompt Too Long 恢复

**恢复策略**：
```
1. Collapse Drain (上下文折叠排空)
   └─ 提交已完成的折叠
   └─ 如果 committed > 0，重试
   
2. Reactive Compact (反应式紧凑)
   └─ 尝试剥离媒体内容
   └─ 如果成功，重试
   
3. 无法恢复
   └─ 产出错误消息
   └─ 终止循环
```

**代码实现**：
```typescript
if (isWithheld413) {
  // 先尝试 collapse drain
  if (feature('CONTEXT_COLLAPSE') && contextCollapse && 
      state.transition?.reason !== 'collapse_drain_retry') {
    const drained = contextCollapse.recoverFromOverflow(messagesForQuery, querySource)
    if (drained.committed > 0) {
      state = { 
        messages: drained.messages, 
        transition: { reason: 'collapse_drain_retry' }, 
        // ...
      }
      continue  // 重新进入循环
    }
  }
  
  // 再尝试 reactive compact
  if (reactiveCompact) {
    const compacted = await reactiveCompact.tryReactiveCompact({...})
    if (compacted) {
      state = { 
        messages: postCompactMessages, 
        transition: { reason: 'reactive_compact_retry' }, 
        // ...
      }
      continue
    }
  }
  
  // 无法恢复
  yield lastMessage
  return { reason: 'prompt_too_long' }
}
```

#### 3.3.2 Max Output Tokens 恢复

**恢复策略**：
```
1. 首次：升级到 64K 输出 (ESCALATED_MAX_TOKENS)
2. 后续：注入恢复消息，最多 3 次
3. 耗尽：产出错误
```

**代码实现**：
```typescript
if (isWithheldMaxOutputTokens(lastMessage)) {
  // 第一次：升级到 64K
  if (capEnabled && maxOutputTokensOverride === undefined) {
    state = { 
      maxOutputTokensOverride: ESCALATED_MAX_TOKENS, 
      transition: { reason: 'max_output_tokens_escalate' } 
    }
    continue
  }
  
  // 后续：恢复消息 (最多 3 次)
  if (maxOutputTokensRecoveryCount < MAX_OUTPUT_TOKENS_RECOVERY_LIMIT) {
    const recoveryMessage = createUserMessage({
      content: 'Output token limit hit. Resume directly...',
      isMeta: true,
    })
    state = {
      messages: [...messagesForQuery, ...assistantMessages, recoveryMessage],
      maxOutputTokensRecoveryCount: maxOutputTokensRecoveryCount + 1,
      transition: { reason: 'max_output_tokens_recovery' }
    }
    continue
  }
  
  // 恢复耗尽
  yield lastMessage
}
```

#### 3.3.3 模型 Fallback

**场景**：主模型不可用或触发错误

**策略**：
```typescript
try {
  for await (const message of deps.callModel({...})) {
    // 流式处理
  }
} catch (innerError) {
  if (innerError instanceof FallbackTriggeredError && fallbackModel) {
    // 切换到备用模型
    currentModel = fallbackModel
    attemptWithFallback = true
    
    // 清空状态
    assistantMessages.length = 0
    toolResults.length = 0
    toolUseBlocks.length = 0
    
    // 丢弃执行器
    streamingToolExecutor.discard()
    streamingToolExecutor = new StreamingToolExecutor(...)
    
    continue  // 重试
  }
  throw innerError
}
```

---

## 4. 关键设计模式总结

### 4.1 异步生成器模式

**整个系统基于 `async function*` 构建**：

```typescript
// QueryEngine 层
async *submitMessage(prompt): AsyncGenerator<SDKMessage> {
  for await (const message of query({...})) {
    // 消息类型分发
    yield normalizedMessage
  }
}

// query 层
async function* queryLoop(params): AsyncGenerator<..., Terminal> {
  while (true) {
    // 上下文管理
    // API 调用
    // 工具执行
    // 结果产出
    yield message
    state = next
  }
}

// API 层
async function* queryModelWithStreaming(): AsyncGenerator<StreamEvent | AssistantMessage> {
  yield* withStreamingVCR(messages, async function* () {
    yield* queryModel(...)
  })
}
```

**优势**：
1. **惰性产出**：每个消息在生成时立即 yield
2. **流式响应**：支持 SSE 流式处理
3. **可控终止**：通过 `return` 提前结束
4. **双向通信**：generator 可接收值

### 4.2 状态不可变更新

**State 对象通过整体替换更新**：
```typescript
const next: State = {
  messages: [...messagesForQuery, ...assistantMessages, ...toolResults],
  toolUseContext: toolUseContextWithQueryTracking,
  turnCount: nextTurnCount,
  maxOutputTokensRecoveryCount: 0,
  transition: { reason: 'next_turn' },
}
state = next  // 整体替换，非部分更新
```

**优势**：
1. **一致性**：避免部分更新导致的不一致
2. **可预测**：每次迭代状态清晰
3. **易调试**：状态快照可追踪

### 4.3 Withholding 机制

**可恢复错误被扣留**：
```typescript
let withheld = false
if (contextCollapse?.isWithheldPromptTooLong(message, ...)) withheld = true
if (reactiveCompact?.isWithheldPromptTooLong(message)) withheld = true
if (isWithheldMaxOutputTokens(message)) withheld = true

if (!withheld) {
  yield yieldMessage  // 只产出非错误消息
}
```

**目的**：防止 SDK 消费者看到中间错误后终止会话

---

**下一步**: [步骤4 - 细粒度功能代码匹配 →](./04-ClaudeCode-细粒度功能代码匹配.md)
