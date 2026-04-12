---
title: 03-核心系统-Agent循环系统
type: source
tags: [Claude Code, Agent 循环, 状态机, AI Agent, 核心系统]
created: 2026-04-11
updated: 2026-04-11
sources:
  - raw/ClaudeCodeSourceDesignAnalyze/03-核心系统-Agent循环系统.md
related: [[02-整体架构设计]], [[Claude Code 源代码深度分析]], [[Agent 系统]], [[Agent 分叉机制]], [[任务系统]], [[工具系统]], [[流式工具执行]], [[上下文压缩]], [[多层错误恢复]], [[Withholding 机制]], [[异步生成器模式]], [[状态不可变更新]]
confidence: high
---

# 03-核心系统-Agent循环系统

## 源文档信息

- **分析版本**: Claude Code v2.1.88
- **分析日期**: 2026年4月10日
- **原始文档**: 核心功能模块深度分析 - Agent 循环系统专项

## 核心摘要

本文档是 Claude Code 源代码分析系列的**核心系统专项分析**，深度剖析了 Agent 工具核心、任务系统实现、多 Agent 协调机制、工具调用引擎、上下文管理四层压缩策略、消息生命周期和错误恢复机制。揭示了极简核心 Agent 循环如何被包裹在生产级编排系统中的完整设计。

---

## 1. Agent 工具核心

### 1.1 Agent 定义加载

**文件位置**: `src/tools/AgentTool/`

AgentTool 是 Claude Code 实现**子 Agent 生成**的核心工具，允许主 Agent 创建和管理子 Agent 任务。

#### 类型体系

```typescript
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
}

export type AgentDefinition =
  | BuiltInAgentDefinition    // source: 'built-in'
  | CustomAgentDefinition     // source: user/project/policy settings
  | PluginAgentDefinition     // source: 'plugin'
```

#### 关键设计

- **联合类型区分来源**：内置、自定义、插件三种 Agent 来源，各自有不同的配置约束
- **丰富的配置项**：工具列表、MCP 服务器、hooks、memory、隔离模式、颜色、模型、effort 等
- **优先级去重**：`activeAgents` 通过优先级去重：内置 < 插件 < 用户 < 项目 < flag < 托管
- **错误隔离**：单个 Agent 文件解析失败记入 `failedFiles`，不影响其他 Agent
- **动态加载**：Agent 从 `.md` frontmatter 或 JSON 动态加载，支持目录热加载

### 1.2 Agent 执行上下文

`ToolUseContext` 中包含 30+ 个字段，核心 Agent 相关字段包括：

| 字段 | 职责 |
|------|------|
| `agentId` | 仅子 Agent 设置 |
| `agentType` | 子 Agent 类型名称 |
| `queryTracking` | 查询链追踪 |
| `messages` | 消息历史 |
| `abortController` | 可链接的 AbortController |
| `getAppState/setAppState` | 状态管理 |
| `setAppStateForTasks` | 异步 Agent 专用状态切换 |
| `setToolJSX` | UI 渲染回调 |
| `preserveToolUseResults` | 队友 Transcript 可见 |
| `localDenialTracking` | 异步子 Agent 本地拒绝追踪 |
| `renderedSystemPrompt` | Fork 子 Agent 共享缓存 |

### 1.3 Agent 分叉机制 (ForkSubagent)

**文件**: `src/tools/AgentTool/forkSubagent.ts`，受 `FORK_SUBAGENT` 特性门控。

#### 分叉消息构建

```text
Fork 消息 = [...原始历史, 完整AssistantMessage(所有tool_use), UserMessage(placeholder结果 + directive)]

所有分叉子 Agent 共享相同的 placeholder 结果文本：
"Fork started — processing in background"

→ 只有最后的 directive 文本块不同，最大化 API 缓存命中率
```

#### 核心特性

- **继承完整上下文**：继承父 Agent 完整对话上下文和系统提示
- **缓存一致性**：通过 `renderedSystemPrompt` 传递已渲染字节
- **独立指令**：每个分叉子 Agent 接收独立 directive，后台执行
- **与协调器模式互斥**
- **防递归机制**：通过检测对话历史中的 `FORK_BOILERPLATE_TAG` 标签，阻止 Fork 子 Agent 再次 Fork

详见：[[Agent 分叉机制]]

---

## 2. Agent 任务系统

### 2.1 任务类型

| 任务类型 | 前缀 | 职责 | 执行方式 |
|---------|------|------|----------|
| `local_bash` | `b` | 本地 Shell 命令 | 进程内 |
| `local_agent` | `a` | 本地 Agent | 进程内（后台） |
| `remote_agent` | `r` | 远程 Agent | 通过 Bridge |
| `in_process_teammate` | `t` | 进程内队友 | 进程内（可见） |
| `local_workflow` | `w` | 本地工作流 | 进程内 |
| `monitor_mcp` | `m` | MCP 监控 | 进程内 |
| `dream` | `d` | 后台思考 | 异步 |

详见：[[任务系统]]

### 2.2 LocalAgentTask 执行流程

**目录**: `src/tasks/LocalAgentTask/`

```text
AgentTool 调用
    │
    ▼
创建 LocalAgentTask
    │
    ├── 生成 Task ID (前缀 'a' + 8 字符随机，使用 case-insensitive-safe 字母表)
    ├── 初始化 Task 状态 (running，非 pending)
    ├── 创建 AbortController（可链接父级 AbortController）
    ├── 初始化输出文件（symlink 到 agent transcript）
    │
    ▼
启动 Agent 执行
    │
    ├── 支持前台/后台模式切换
    │   ├── registerAsyncAgent: 直接后台运行
    │   └── registerAgentForeground: 前台运行，可后台化
    ├── 执行工具循环
    ├── 进度追踪 (ProgressTracker)
    │   ├── token 计数 (分离 input/output)
    │   └── 最近活动记录 (最多 5 条)
    │
    ▼
完成/失败/终止
    │
    ├── 状态更新: running → completed/failed/killed
    ├── 记录 endTime + evictAfter 延迟清理
    ├── 清理资源（unregisterCleanup）
    ├── 通过 enqueueAgentNotification 通知父 Agent
    │
    ▼
返回结果给父 Agent
```

### 2.3 RemoteAgentTask

**目录**: `src/tasks/RemoteAgentTask/`

通过 Bridge 执行：
```text
本地请求 → Bridge → 远程会话 → 执行 → 返回结果
              ↑
              └─ sessionRunner.ts (进程生成)
              └─ bridgeMessaging.ts (消息中继)
```

### 2.4 多 Agent 协调

#### InProcessTeammateTask (`src/tasks/InProcessTeammateTask/`)

- 同一进程内执行
- 共享部分状态
- 低开销协调
- Transcript 对用户可见

#### DreamTask (`src/tasks/DreamTask/`)

- 后台预处理任务
- 不阻塞用户交互
- 异步执行
- 结果可选

---

## 3. 工具调用系统

### 3.1 工具泛型接口

**核心文件**: `src/Tool.ts`

```typescript
export type Tool<
  Input extends AnyObject = AnyObject,
  Output = unknown,
  P extends ToolProgressData = ToolProgressData,
> = {
  // 标识
  readonly name: string
  aliases?: string[]
  readonly inputSchema: Input
  maxResultSizeChars: number

  // 生命周期方法
  call(args, context, canUseTool, parentMessage, onProgress): Promise<ToolResult<Output>>
  validateInput?(input, context): Promise<ValidationResult>
  checkPermissions(input, context): Promise<PermissionResult>

  // 能力标识
  isConcurrencySafe(input): boolean
  isEnabled(): boolean
  isReadOnly(input): boolean
  isDestructive?(input): boolean
  interruptBehavior?(): 'cancel' | 'block'
  isOpenWorld?(input): boolean
  requiresUserInteraction?(): boolean

  // AI 面向
  prompt(options): Promise<string>
  description(input, options): Promise<string>
  toAutoClassifierInput(input): unknown

  // UI 渲染
  renderToolUseMessage(input, options): React.ReactNode
  renderToolResultMessage?(content, options): React.ReactNode
  renderToolUseProgressMessage?(progress, options): React.ReactNode
  // ... 更多渲染方法

  // 高级特性
  searchHint?: string
  readonly shouldDefer?: boolean
  readonly alwaysRead?: boolean
  readonly strict?: boolean
  // ... 更多高级特性
}
```

#### 设计亮点

1. **泛型类型安全**：通过 Zod schema 实现输入输出类型推导
2. **buildTool 工厂函数**：提供安全默认值，工具只需覆盖差异化逻辑
3. **ToolDef 与 Tool 分离**：ToolDef 允许可选实现，buildTool 填充默认值后产出完整 Tool
4. **关注点分离**：生命周期、能力、渲染、AI 面向清晰分离
5. **扩展点丰富**：别名、MCP 元数据、结果持久化阈值、工具搜索/分组渲染等
6. **`maxResultSizeChars`**：超过阈值的结果自动持久化到磁盘，避免内存溢出

详见：[[工具系统]]

### 3.2 StreamingToolExecutor

**文件**: `src/services/tools/StreamingToolExecutor.ts` (530 行)

#### 核心职责

- 流式工具执行
- 并发控制
- 结果排序保持

#### 关键数据结构

```typescript
type TrackedTool = {
  id: string
  block: ToolUseBlock
  assistantMessage: AssistantMessage
  status: 'queued' | 'executing' | 'completed' | 'yielded'
  isConcurrencySafe: boolean
  promise?: Promise<void>
  results?: Message[]
  pendingProgress: Message[]
  contextModifiers?: Array<(context: ToolUseContext) => ToolUseContext>
}
```

#### 并发控制策略

| 规则 | 行为 |
|------|------|
| 并发安全工具 | 可以与其他并发安全工具并行执行 |
| 非并发安全工具 | 必须独占执行 (exclusive access) |
| Bash 错误级联 | Bash 工具错误时，兄弟进程立即终止 |
| 结果顺序保持 | 结果按照工具接收顺序产出 |
| discard() | 丢弃所有待处理/进行中工具（用于 fallback 场景） |

详见：[[流式工具执行]]

### 3.3 工具编排 (toolOrchestration)

**文件**: `src/services/tools/toolOrchestration.ts`

**核心函数**: `runTools()`

```text
1. 分区：并发安全 vs 非并发安全（partitionToolCalls）
2. 并发执行并发安全工具（runToolsConcurrently）
   - contextModifier 延迟应用，避免竞态
3. 串行执行非并发安全工具（runToolsSerially）
4. 产出 MessageUpdate（包含 message 和 newContext）
```

### 3.4 工具权限检查流程

**5 层权限防线**：

```text
1. validateInput() ── 工具级输入验证
       ↓ (失败则拒绝)
2. checkPermissions() ── 工具级权限检查
       ↓ (工具特定逻辑)
3. Hook 检查 ── PreToolUse/PostToolUse 钩子
       ↓ (规则匹配)
4. 权限模式检查 ── yolo/auto/default
       ↓ (模式决策)
5. 分类器 + UI 对话框 ── 用户决策
       ↓ (最终确认)
执行工具
```

#### Bash 工具安全检查

- AST 解析命令结构
- 危险命令检测 (`rm -rf /`, `sudo` 等)
- 命令分类 (只读/写/破坏性)
- 环境变量检查

详见：[[权限控制]]

---

## 4. 上下文管理系统

### 4.1 四层压缩策略

#### 层级 1: History Snip (历史裁剪)

- **特性门控**: `HISTORY_SNIP`
- 移除旧消息标记
- 减少内存中的消息数组
- 基于 token 计数触发

#### 层级 2: Microcompact (微压缩)

- **文件**: `src/services/compact/microCompact.ts`
- 轻量级压缩
- 支持缓存编辑 (`CACHED_MICROCOMPACT`)
- 不阻塞主循环

#### 层级 3: Context Collapse (上下文折叠)

- **特性门控**: `CONTEXT_COLLAPSE`
- 将多轮对话折叠为摘要
- 摘要存储在独立 store 中
- 跨 turn 持久化
- 注：在当前源码版本中未找到独立实现目录，可能已合并到 compact 模块中

#### 层级 4: Auto Compact (自动压缩)

- **文件**: `src/services/compact/autoCompact.ts` (351 行)

**触发阈值**：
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
- 保留 13K token 缓冲区
- 最多 3 次连续失败 (熔断器)
- 优先尝试 `sessionMemoryCompaction`，回退到 `compactConversation`
- 支持环境变量 `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE` 和 `CLAUDE_CODE_AUTO_COMPACT_WINDOW` 覆盖

详见：[[上下文压缩]]

### 4.2 消息生命周期

#### 消息类型系统

```typescript
export type Message =
  | UserMessage           // 用户消息
  | AssistantMessage      // 助手消息
  | SystemMessage         // 系统消息（含 SystemLocalCommandMessage）
  | ProgressMessage       // 进度消息（泛型，支持 ToolProgressData 等子类型）
  | AttachmentMessage     // 附件消息
```

#### 紧凑边界机制

- 管理长对话的内存使用
- 只发送最近的消息给 API
- 支持 GC 回收旧消息
- 转录记录策略：assistant 消息 fire-and-forget 写入，其他消息 await 写入

### 4.3 错误恢复机制

详见：[[多层错误恢复]]

#### Prompt Too Long 恢复

```text
1. Collapse Drain (上下文折叠排空)
   └─ 提交已完成的折叠
   └─ 如果 committed > 0，重试
2. Reactive Compact (反应式紧凑)
   └─ 尝试剥离媒体内容
   └─ 如果成功，重试
3. 无法恢复
   └─ 产出错误消息，终止循环
```

#### Max Output Tokens 恢复

```text
1. 首次：升级到 64K 输出 (ESCALATED_MAX_TOKENS)
2. 后续：注入恢复消息，最多 3 次
3. 耗尽：产出错误
```

#### 模型 Fallback

```text
主模型不可用或触发错误
  → 切换到备用模型 (fallbackModel)
  → 清空状态 (assistantMessages/toolResults/toolUseBlocks)
  → 丢弃执行器 (streamingToolExecutor.discard())
  → 重试
```

### 4.4 Withholding 机制

**可恢复错误被扣留**，防止 SDK 消费者看到中间错误后终止会话：

```typescript
let withheld = false
if (contextCollapse?.isWithheldPromptTooLong(message)) withheld = true
if (reactiveCompact?.isWithheldPromptTooLong(message)) withheld = true
if (isWithheldMaxOutputTokens(message)) withheld = true

if (!withheld) {
  yield yieldMessage  // 只产出非错误消息
}
```

详见：[[Withholding 机制]]

---

## 5. 关键设计模式

### 5.1 异步生成器模式

整个系统基于 `async function*` 构建：

```typescript
// QueryEngine 层
async *submitMessage(prompt): AsyncGenerator<SDKMessage> { ... }

// query 层
async function* queryLoop(params): AsyncGenerator<..., Terminal> { ... }

// API 层
async function* queryModelWithStreaming(): AsyncGenerator<...> {
  yield* withStreamingVCR(messages, async function* () {
    yield* queryModel(...)
  })
}
```

**优势**：惰性产出、流式响应、可控终止、双向通信

详见：[[异步生成器模式]]

### 5.2 状态不可变更新

State 对象通过整体替换更新，非部分更新：

```typescript
const next: State = {
  messages: [...messagesForQuery, ...assistantMessages, ...toolResults],
  toolUseContext: toolUseContextWithQueryTracking,
  turnCount: nextTurnCount,
  maxOutputTokensRecoveryCount: 0,
  transition: { reason: 'next_turn' },
}
state = next
```

**优势**：一致性、可预测、易调试

详见：[[状态不可变更新]]

---

## 关联页面

- 架构概览：[[02-整体架构设计]]
- 主分析页面：[[Claude Code 源代码深度分析]]
- Agent 相关：[[Agent 系统]]、[[Agent 分叉机制]]、[[任务系统]]
- 工具相关：[[工具系统]]、[[流式工具执行]]、[[权限控制]]
- 上下文管理：[[上下文压缩]]、[[多层错误恢复]]、[[Withholding 机制]]
- 设计模式：[[异步生成器模式]]、[[状态不可变更新]]
