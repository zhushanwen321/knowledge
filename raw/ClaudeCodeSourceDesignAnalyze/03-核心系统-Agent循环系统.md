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
export type BaseAgentDefinition = {
  agentType: string
  whenToUse: string
  tools?: string[]
  disallowedTools?: string[]
  skills?: string[]
  mcpServers?: AgentMcpServerSpec[]
  hooks?: HooksSettings
  color?: AgentColorName
  model?: string
  effort?: EffortValue
  permissionMode?: PermissionMode
  maxTurns?: number
  background?: boolean
  initialPrompt?: string
  memory?: AgentMemoryScope
  isolation?: 'worktree' | 'remote'
  // ... 更多字段
}

export type AgentDefinition =
  | BuiltInAgentDefinition    // source: 'built-in'
  | CustomAgentDefinition     // source: user/project/policy settings
  | PluginAgentDefinition     // source: 'plugin'

export type AgentDefinitionsResult = {
  activeAgents: AgentDefinition[]
  allAgents: AgentDefinition[]
  failedFiles?: Array<{ path: string; error: string }>
  allowedAgentTypes?: string[]
}
```

**关键设计**：
- Agent 定义采用联合类型，区分内置、自定义、插件三种来源
- 基础类型 BaseAgentDefinition 包含丰富配置：工具列表、MCP 服务器、hooks、memory、隔离模式等
- `activeAgents` 通过优先级去重：内置 < 插件 < 用户 < 项目 < flag < 托管
- 错误隔离：单个 Agent 文件解析失败记入 `failedFiles`，不影响其他 Agent
- Agent 从 `.md` frontmatter 或 JSON 动态加载，支持目录热加载

#### 1.1.2 Agent 执行上下文

```typescript
// ToolUseContext 中的关键 Agent 相关字段
export type ToolUseContext = {
  // ===== Agent 标识 =====
  agentId?: AgentId              // 仅子 Agent 设置
  agentType?: string             // 子 Agent 类型名称
  queryTracking?: QueryChainTracking  // 查询链追踪

  // ===== 核心状态 =====
  messages: Message[]            // 消息历史
  abortController: AbortController
  readFileState: FileStateCache
  options: {                     // 工具选项（命令、工具列表、MCP 客户端等）
    commands: Command[]
    tools: Tools
    mainLoopModel: string
    mcpClients: MCPServerConnection[]
    agentDefinitions: AgentDefinitionsResult
    // ...
  }

  // ===== 状态管理 =====
  getAppState(): AppState
  setAppState(f: (prev: AppState) => AppState): void
  setAppStateForTasks?: (f: (prev: AppState) => AppState) => void  // 异步 Agent 专用

  // ===== 渲染与交互 =====
  setToolJSX?: SetToolJSXFn      // UI 渲染回调
  addNotification?: (notif: Notification) => void
  requestPrompt?: (...) => (...)  // 交互式用户提示

  // ===== 子 Agent 特有 =====
  preserveToolUseResults?: boolean     // 队友 Transcript 可见
  localDenialTracking?: DenialTrackingState  // 异步子 Agent 本地拒绝追踪
  renderedSystemPrompt?: SystemPrompt  // Fork 子 Agent 共享缓存

  // ... 还有 30+ 个字段
}
```

#### 1.1.3 Agent 分叉机制

**ForkSubagent** (`src/tools/AgentTool/forkSubagent.ts`) 实现了 Agent 分叉，受 `FORK_SUBAGENT` 特性门控：
- 继承父 Agent 完整对话上下文和系统提示
- 通过 `toolUseContext.renderedSystemPrompt` 传递已渲染字节，保证缓存一致性
- 每个分叉子 Agent 接收独立指令（directive），后台执行
- 与协调器模式（coordinator mode）互斥

**分叉消息构建**：

```mermaid
flowchart TD
    subgraph Fork消息结构
        A[原始历史消息] --> B[完整AssistantMessage<br/>所有tool_use]
        B --> C[UserMessage<br/>placeholder结果 + directive]
    end

    subgraph 共享内容
        D["Fork started — processing<br/>in background<br/>(所有子Agent相同)"]
    end

    subgraph 差异化内容
        E["directive 文本块<br/>(每个子Agent不同)"]
    end

    C --> D
    D --> E

    F[防递归机制] -.->|检测| G[FORK_BOILERPLATE_TAG]
    G -.->|阻止| H[Fork子Agent再次Fork]

    style D fill:#e8f5e9
    style E fill:#fff3e0
```

**防递归机制**：通过检测对话历史中的 `FORK_BOILERPLATE_TAG` 标签，阻止 Fork 子 Agent 再次 Fork。

### 1.2 Agent 任务系统

**任务类型** (`src/Task.ts`)：

| 任务类型 | 前缀 | 职责 | 执行方式 |
|---------|------|------|----------|
| `local_bash` | `b` | 本地 Shell 命令 | 进程内 |
| `local_agent` | `a` | 本地 Agent | 进程内（后台） |
| `remote_agent` | `r` | 远程 Agent | 通过 Bridge |
| `in_process_teammate` | `t` | 进程内队友 | 进程内（可见） |
| `local_workflow` | `w` | 本地工作流 | 进程内 |
| `monitor_mcp` | `m` | MCP 监控 | 进程内 |
| `dream` | `d` | 后台思考 | 异步 |

#### 1.2.1 LocalAgentTask 实现

**目录**: `src/tasks/LocalAgentTask/`

**执行流程**：

```mermaid
flowchart TD
    A[AgentTool 调用] --> B[创建 LocalAgentTask]
    B --> C[生成 Task ID<br/>前缀'a' + 8字符随机]
    C --> D[初始化 Task 状态<br/>running, 非pending]
    D --> E[创建 AbortController<br/>可链接父级]
    E --> F[初始化输出文件<br/>symlink到agent transcript]
    F --> G[启动 Agent 执行]

    G --> H{前台/后台?}
    H -->|后台| I[registerAsyncAgent]
    H -->|前台| J[registerAgentForeground<br/>可后台化]

    I --> K[执行工具循环]
    J --> K

    K --> L[ProgressTracker]
    L --> M[token计数<br/>分离input/output]
    L --> N[最近活动记录<br/>最多5条]

    K --> O{完成/失败/终止}
    O --> P[状态更新<br/>running→completed/failed/killed]
    P --> Q[记录endTime<br/>+ evictAfter延迟清理]
    Q --> R[清理资源<br/>unregisterCleanup]
    R --> S[通知父Agent<br/>enqueueAgentNotification]
    S --> T[返回结果给父Agent]
```

#### 1.2.2 RemoteAgentTask 实现

**目录**: `src/tasks/RemoteAgentTask/`

**通过 Bridge 执行**：

```mermaid
flowchart LR
    A[本地请求] --> B[Bridge]
    B --> C[远程会话]
    C --> D[执行]
    D --> E[返回结果]

    B -.->|进程生成| F[sessionRunner.ts]
    B -.->|消息中继| G[bridgeMessaging.ts]

    style A fill:#e1f5ff
    style C fill:#fff4e1
    style E fill:#e8f5e9
```

### 1.3 多 Agent 协调

#### 1.3.1 进程内队友 (InProcessTeammateTask)

**目录**: `src/tasks/InProcessTeammateTask/`

**特点**：
- 同一进程内执行
- 共享部分状态
- 低开销协调
- Transcript 对用户可见

#### 1.3.2 DreamTask (后台思考)

**目录**: `src/tasks/DreamTask/`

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
  // ===== 标识 =====
  readonly name: string
  aliases?: string[]                           // 别名（兼容重命名）
  readonly inputSchema: Input                  // Zod schema
  inputJSONSchema?: ToolInputJSONSchema        // MCP 工具直接 JSON Schema
  outputSchema?: z.ZodType<unknown>
  maxResultSizeChars: number                   // 结果持久化阈值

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
  isOpenWorld?(input: z.infer<Input>): boolean
  requiresUserInteraction?(): boolean
  isMcp?: boolean
  isLsp?: boolean

  // ===== AI 面向 =====
  prompt(options): Promise<string>
  description(input, options): Promise<string>
  toAutoClassifierInput(input): unknown
  userFacingName(input): string
  getActivityDescription?(input): string | null
  getToolUseSummary?(input): string | null

  // ===== UI 渲染 =====
  renderToolUseMessage(input, options): React.ReactNode
  renderToolResultMessage?(content, options): React.ReactNode
  renderToolUseProgressMessage?(progress, options): React.ReactNode
  renderToolUseRejectedMessage?(input, options): React.ReactNode
  renderToolUseErrorMessage?(result, options): React.ReactNode
  renderGroupedToolUse?(toolUses, options): React.ReactNode | null

  // ===== 高级特性 =====
  searchHint?: string              // ToolSearch 关键词
  readonly shouldDefer?: boolean   // 延迟加载 (ToolSearch)
  readonly alwaysLoad?: boolean    // 永不延迟
  readonly strict?: boolean        // 严格模式
  mcpInfo?: { serverName: string; toolName: string }
  backfillObservableInput?(input): void
  preparePermissionMatcher?(input): Promise<(pattern: string) => boolean>
  isTransparentWrapper?(): boolean
  isResultTruncated?(output): boolean
  getPath?(input): string
}
```

**设计亮点**：
1. **泛型类型安全**：通过 Zod schema 实现输入输出类型推导
2. **buildTool 工厂函数**：提供安全默认值（isEnabled=true, isConcurrencySafe=false, isReadOnly=false），工具只需覆盖差异化逻辑
3. **ToolDef 与 Tool 分离**：ToolDef 允许可选实现，buildTool 填充默认值后产出完整 Tool
4. **关注点分离**：生命周期、能力、渲染、AI 面向清晰分离
5. **扩展点丰富**：别名、MCP 元数据、结果持久化阈值、工具搜索/分组渲染等
6. **`maxResultSizeChars`**：超过阈值的结果自动持久化到磁盘，避免内存溢出

### 2.2 工具执行引擎

#### 2.2.1 StreamingToolExecutor

**文件**: `src/services/tools/StreamingToolExecutor.ts` (530 行)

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
  contextModifiers?: Array<(context: ToolUseContext) => ToolUseContext>
}
```

**并发控制策略**：
```typescript
class StreamingToolExecutor {
  private tools: TrackedTool[] = []
  private toolUseContext: ToolUseContext
  private hasErrored = false
  private siblingAbortController: AbortController  // Bash 错误时级联取消
  private discarded = false

  addTool(block, assistantMessage): void {
    // 1. 查找工具定义（找不到则立即返回错误结果）
    // 2. 创建 TrackedTool
    // 3. 检查并发条件
    // 4. 立即执行或排队
  }

  discard(): void {
    // 丢弃所有待处理/进行中工具（用于 fallback 场景）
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
  toolUseMessages: ToolUseBlock[],
  assistantMessages: AssistantMessage[],
  canUseTool: CanUseToolFn,
  toolUseContext: ToolUseContext,
): AsyncGenerator<MessageUpdate, void> {
  // 1. 分区：并发安全 vs 非并发安全（partitionToolCalls）
  // 2. 并发执行并发安全工具（runToolsConcurrently）
  //    - contextModifier 延迟应用，避免竞态
  // 3. 串行执行非并发安全工具（runToolsSerially）
  // 4. 产出 MessageUpdate（包含 message 和 newContext）
}
```

### 2.3 工具权限检查流程

**5 层权限防线**：

```mermaid
flowchart TD
    A[工具调用请求] --> B{1. validateInput<br/>工具级输入验证}
    B -->|失败| Z[拒绝]
    B -->|通过| C{2. checkPermissions<br/>工具级权限检查}
    C -->|失败| Z
    C -->|通过| D{3. Hook检查<br/>PreToolUse/PostToolUse}
    D -->|失败| Z
    D -->|通过| E{4. 权限模式检查<br/>yolo/auto/default}
    E -->|需用户确认| F{5. 分类器 + UI对话框<br/>用户决策}
    E -->|自动允许| G[执行工具]
    F -->|允许| G
    F -->|拒绝| Z
    G --> H[返回结果]

    style Z fill:#ffebee
    style G fill:#e8f5e9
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

> 注：在当前源码版本中未找到 `src/services/contextCollapse/` 目录的独立实现。
> 该功能可能已合并到 compact 模块中，或通过特性门控动态加载。
> 以下描述基于代码中 `contextCollapse` 对象的使用推断。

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

**文件**: `src/services/compact/autoCompact.ts` (351 行)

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
- `getEffectiveContextWindowSize()` 计算：`contextWindow - min(maxOutputTokensForModel, 20K)`
- 保留 13K token 缓冲区（`AUTOCOMPACT_BUFFER_TOKENS`）
- 最多 3 次连续失败 (熔断器，`MAX_CONSECUTIVE_AUTOCOMPACT_FAILURES`）
- 优先尝试 `sessionMemoryCompaction`，回退到 `compactConversation`
- 支持环境变量 `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE` 和 `CLAUDE_CODE_AUTO_COMPACT_WINDOW` 覆盖

**压缩流程**：

```mermaid
flowchart TD
    subgraph Layer1[第一层: History Snip]
        A1[特性门控: HISTORY_SNIP] --> A2[移除旧消息标记]
        A2 --> A3[基于token计数触发]
    end

    subgraph Layer2[第二层: Microcompact]
        B1[轻量级压缩] --> B2[支持缓存编辑<br/>CACHED_MICROCOMPACT]
        B2 --> B3[不阻塞主循环]
    end

    subgraph Layer3[第三层: Context Collapse]
        C1[特性门控: CONTEXT_COLLAPSE] --> C2[多轮对话折叠为摘要]
        C2 --> C3[摘要存储在独立store]
        C3 --> C4[跨turn持久化]
    end

    subgraph Layer4[第四层: Auto Compact]
        D1[检查token使用] --> D2{超过阈值?}
        D2 -->|否| D3[跳过压缩]
        D2 -->|是| D4[调用compactConversation]
        D4 --> D5[创建forked agent]
        D5 --> D6[生成对话摘要]
        D6 --> D7[保留最近上下文]
    end

    A3 --> B1
    B3 --> C1
    C4 --> D1

    style Layer1 fill:#e3f2fd
    style Layer2 fill:#e8f5e9
    style Layer3 fill:#fff3e0
    style Layer4 fill:#f3e5f5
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

**类型定义**: 通过 `import type { Message, UserMessage, ... } from './types/message.js'` 引入
（类型文件由 bun bundle 编译生成，源码中通过 Tool.ts 和各模块 import 使用）

**核心消息类型**（基于源码 import 推断）：
```typescript
export type Message =
  | UserMessage           // 用户消息
  | AssistantMessage      // 助手消息
  | SystemMessage         // 系统消息（含 SystemLocalCommandMessage）
  | ProgressMessage       // 进度消息（泛型，支持 ToolProgressData 等子类型）
  | AttachmentMessage     // 附件消息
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

```mermaid
flowchart TD
    A[检测到 413 错误<br/>Prompt Too Long] --> B{CONTEXT_COLLAPSE<br/>特性启用?}

    B -->|是| C{非collapse_drain_retry?}
    B -->|否| D{reactiveCompact<br/>可用?}

    C -->|是| E[collapse drain<br/>提交已完成的折叠]
    C -->|否| D

    E --> F{committed > 0?}
    F -->|是| G[状态更新<br/>reason: collapse_drain_retry]
    F -->|否| D

    G --> H[重新进入循环]

    D -->|是| I[reactive compact<br/>尝试剥离媒体内容]
    D -->|否| J[无法恢复<br/>产出错误消息<br/>终止循环]

    I --> K{压缩成功?}
    K -->|是| L[状态更新<br/>reason: reactive_compact_retry]
    K -->|否| J

    L --> H

    style J fill:#ffebee
    style H fill:#e8f5e9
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

```mermaid
flowchart TD
    A[检测到 Max Output<br/>Tokens 超限] --> B{首次超限<br/>且capEnabled?}

    B -->|是| C[升级到64K输出<br/>ESCALATED_MAX_TOKENS]
    B -->|否| D{恢复次数<br/>< 3?}

    C --> E[状态更新<br/>reason: max_output_tokens_escalate]
    E --> F[重新进入循环]

    D -->|是| G[注入恢复消息<br/>'Output token limit hit.<br/>Resume directly...']
    D -->|否| H[恢复耗尽<br/>产出错误]

    G --> I[状态更新<br/>reason: max_output_tokens_recovery<br/>count++]
    I --> F

    style H fill:#ffebee
    style F fill:#e8f5e9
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

```mermaid
flowchart TD
    A[调用 callModel] --> B{捕获异常?}

    B -->|否| C[正常流式处理]
    B -->|是| D{FallbackTriggeredError<br/>且有fallbackModel?}

    D -->|否| E[抛出异常]
    D -->|是| F[切换到备用模型<br/>currentModel = fallbackModel]

    F --> G["清空状态<br/>assistantMessages = []<br/>toolResults = []<br/>toolUseBlocks = []"]
    G --> H[丢弃执行器<br/>streamingToolExecutor.discard]
    H --> I[创建新执行器]
    I --> J[重试]

    style E fill:#ffebee
    style C fill:#e8f5e9
    style J fill:#fff3e0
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
