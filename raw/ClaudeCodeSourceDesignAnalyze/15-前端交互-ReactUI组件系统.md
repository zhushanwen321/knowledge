# Claude Code 源代码深度分析 - 步骤6：前端交互和CLI设计

> **分析日期**: 2026年4月10日
> **分析版本**: Claude Code v2.1.88

---

## 1. CLI 基础设施

### 1.1 入口点

**文件**: `src/entrypoints/cli.tsx`

**CLI 命令**：
```bash
claude                          # 启动交互式会话
claude -p "prompt"              # 执行提示
claude --version                # 显示版本
claude --help                   # 显示帮助
claude /compact                 # 执行命令
```

### 1.2 传输层

**目录**: `src/cli/transports/`

**传输类型**：
- **HybridTransport** - 混合传输：WebSocket 接收 + HTTP POST 发送，用于实时事件流
- **SSETransport** - Server-Sent Events 传输，支持自动重连（指数退避，最长 10 分钟放弃）
- **WebSocketTransport** - WebSocket 双向传输，支持 keep-alive 和重连
- **ccrClient** - CCR（Cloud Control Room）专用客户端传输
- **SerialBatchEventUploader** - 批量事件上传器，将事件序列化后上传

### 1.3 命令处理器

**目录**: `src/cli/handlers/`

处理 CLI 参数解析和命令路由

---

## 2. REPL 交互系统

### 2.1 REPL 引导

**文件**: `src/main.tsx` (4,683 行)

**引导流程**:

```mermaid
flowchart LR
    A["1. 解析命令行参数"] --> B["2. 初始化配置"]
    B --> C["3. 创建工作目录"]
    C --> D["4. 加载设置"]
    D --> E["5. 连接 MCP 服务器"]
    E --> F["6. 初始化 React/Ink 应用"]
    F --> G["7. 启动 REPL 循环"]

    classDef step fill:#4A90D9,color:#fff
    class A,B,C,D,E,F,G step
```

### 2.2 REPL 循环

```typescript
async function runRepl(): Promise<void> {
  // 初始化
  const queryEngine = new QueryEngine(config)
  
  // 主循环
  while (true) {
    // 显示提示符
    const input = await readline()
    
    // 处理退出
    if (input === '/quit' || input === 'Ctrl+D') {
      break
    }
    
    // 处理输入
    for await (const message of queryEngine.submitMessage(input)) {
      // 渲染消息
      renderMessage(message)
    }
  }
}
```

### 2.3 输入处理

**特性**：
- 多行输入
- 命令自动补全
- 历史记录导航
- 快捷键支持

---

## 3. React/Ink 终端 UI

### 3.1 技术栈

**框架**：
- **React** - UI 组件框架
- **Ink** - 终端 UI 渲染器（自定义构建版本，`src/ink/`）
- **Yoga** - Flexbox 布局引擎

### 3.2 组件架构

```mermaid
graph TD
    App["App (根组件)<br/>提供全局 Context"] --> FPS["FpsMetricsProvider<br/>FPS 监控"]
    App --> Stats["StatsProvider<br/>统计信息"]
    App --> AppState["AppStateProvider<br/>全局状态 + Mailbox + Voice"]

    AppState --> REPL["REPL (屏幕组件)<br/>真正的 UI 编排层"]

    REPL --> VirtualList["VirtualMessageList<br/>虚拟滚动消息列表"]
    REPL --> Spinner["Spinner<br/>加载指示器<br/>含动画行和 glimmer 效果"]
    REPL --> PromptInput["PromptInput<br/>输入框组件"]
    REPL --> Permission["PermissionRequest<br/>权限请求对话框"]

    VirtualList --> Message["Message (消息分发器)"]

    Message --> UserText["UserTextMessage<br/>用户文本消息"]
    Message --> AssistantText["AssistantTextMessage<br/>助手文本消息"]
    Message --> AssistantTool["AssistantToolUseMessage<br/>助手工具调用"]
    Message --> AssistantThink["AssistantThinkingMessage<br/>思考过程"]
    Message --> UserToolResult["UserToolResultMessage<br/>工具结果"]
    Message --> CollapsedRead["CollapsedReadSearchContent<br/>折叠的搜索/读取"]
    Message --> SystemText["SystemTextMessage<br/>系统消息"]
    Message --> Attachment["AttachmentMessage<br/>附件消息"]

    UserToolResult --> ToolSuccess["UserToolSuccessMessage"]
    UserToolResult --> ToolError["UserToolErrorMessage"]
    UserToolResult --> ToolReject["UserToolRejectMessage"]
    UserToolResult --> ToolCancel["UserToolCanceledMessage"]

    classDef root fill:#4A90D9,color:#fff
    classDef provider fill:#7ED321,color:#fff
    classDef screen fill:#F5A623,color:#fff
    classDef component fill:#BD10E0,color:#fff
    classDef leaf fill:#B8E986,color:#333

    class App root
    class FPS,Stats,AppState provider
    class REPL screen
    class VirtualList,Message,Spinner,PromptInput,Permission component
    class UserText,AssistantText,AssistantTool,AssistantThink,UserToolResult,CollapsedRead,SystemText,Attachment,ToolSuccess,ToolError,ToolReject,ToolCancel leaf
```

**说明**：`App` 组件（`src/components/App.tsx`）本身不包含 UI 布局，只提供 Context Provider 嵌套。实际 UI 编排在 `REPL` 屏幕组件（`src/screens/REPL.tsx`）中完成。

---

## 4. 核心 UI 组件

### 4.1 设计系统

**目录**: `src/components/design-system/`

**基础原语**：
- `ThemedText` / `ThemedBox` - 带主题色的文本/容器组件
- `ThemeProvider` - 主题上下文 Provider
- `Dialog` - 对话框布局原语
- `Divider` - 分隔线
- `FuzzyPicker` - 模糊选择器
- `Tabs` / `ListItem` / `ProgressBar` - 通用 UI 原语
- `StatusIcon` / `LoadingState` - 状态指示
- `KeyboardShortcutHint` / `ConfigurableShortcutHint` - 快捷键提示
- `Ratchet` - 渐进式披露组件
- `Pane` - 面板布局

**核心工具**：
- `color.ts` - 颜色工具函数（`byline.tsx` 用于消息头行样式）

### 4.2 消息渲染

**目录**: `src/components/messages/`

消息渲染由 `Message.tsx` 组件作为分发器，根据 `message.type` 路由到不同的子组件。每条 assistant 消息的内容块（content blocks）逐个渲染。

#### 4.2.1 用户消息

**文件**: `UserTextMessage.tsx`

用户文本消息的渲染逻辑较复杂，内部根据内容特征分发到多个子组件：
- `UserPlanMessage` - 包含计划内容的用户消息
- `UserBashInputMessage` / `UserBashOutputMessage` - Bash 输入/输出
- `UserCommandMessage` - 斜杠命令消息
- `UserPromptMessage` - 提示词消息
- `UserImageMessage` - 图片粘贴消息
- `UserTeammateMessage` - Teammate 相关消息
- `UserMemoryInputMessage` - 记忆输入消息
- `UserResourceUpdateMessage` - MCP 资源更新
- `UserAgentNotificationMessage` - Agent 通知消息

#### 4.2.2 助手文本消息

**文件**: `AssistantTextMessage.tsx`

渲染助手的文本回复，处理多种错误场景（API Key 无效、速率限制、Token 不足等），并使用 `Markdown` 组件渲染 Markdown 格式内容。

#### 4.2.3 助手工具调用消息

**文件**: `AssistantToolUseMessage.tsx`

渲染助手发起的工具调用。核心逻辑：
1. 通过 `findToolByName` 查找工具定义
2. 使用 `tool.inputSchema.safeParse` 验证输入
3. 通过 `tool.userFacingName()` 获取用户可见的工具名称
4. 工具在执行中时显示 `ToolUseLoader` 动画
5. 权限检查中时显示分类器状态

#### 4.2.4 助手思考消息

**文件**: `AssistantThinkingMessage.tsx` / `AssistantRedactedThinkingMessage.tsx`

渲染思维链（thinking blocks），支持展开/折叠（`CtrlOToExpand`）。

#### 4.2.5 工具结果消息

**目录**: `UserToolResultMessage/`（包含多个子组件）

`UserToolResultMessage` 根据结果类型分发：
- `UserToolSuccessMessage` - 工具执行成功
- `UserToolErrorMessage` - 工具执行错误
- `UserToolRejectMessage` - 用户拒绝权限
- `UserToolCanceledMessage` - 用户取消执行

每个工具可以通过 `renderToolResultMessage()` 方法自定义结果渲染，签名：

```typescript
renderToolResultMessage?(
  content: Output,
  progressMessagesForMessage: ProgressMessage[],
  options: {
    style?: 'condensed'
    theme: ThemeName
    tools: Tools
    verbose: boolean
    isTranscriptMode?: boolean
    isBriefOnly?: boolean
    input?: unknown
  },
): React.ReactNode
```

### 4.3 进度消息

**文件**: `HookProgressMessage.tsx`

工具执行过程中的进度渲染。`AssistantToolUseMessage` 中检测 `inProgressToolUseIDs` 来判断工具是否正在执行，执行中时显示 `ToolUseLoader` 动画。

### 4.4 搜索/读取操作折叠

**文件**: `CollapsedReadSearchContent.tsx`、`src/utils/collapseReadSearch.ts`

连续的搜索/读取操作会被自动折叠为一个组（`CollapsedReadSearchGroup`），减少视觉噪音。工具通过 `isSearchOrReadCommand()` 方法声明自己的操作类型：

```typescript
// Tool.ts 中的接口定义
isSearchOrReadCommand?(input: z.infer<Input>): {
  isSearch: boolean   // grep, find, glob 等搜索操作
  isRead: boolean     // cat, head, file read 等读取操作
  isList?: boolean    // ls, tree, du 等列表操作（可选）
}
```

实现此方法的工具包括：`GrepTool`、`GlobTool`、`FileReadTool`、`BashTool`、`PowerShellTool`。

折叠后显示摘要信息（如文件数、匹配数），用户可通过 `Ctrl+O` 展开查看详细内容。折叠组还支持 `isAbsorbedSilently` 标记，用于 SnipTool、ToolSearchTool 等元操作。

### 消息分发架构

```mermaid
flowchart TD
    Message["Message.tsx<br/>消息分发器"] --> Type{"message.type"}

    Type -->|user| UserText["UserTextMessage"]
    Type -->|assistant| AssistantText["AssistantTextMessage"]
    Type -->|tool_use| AssistantTool["AssistantToolUseMessage"]
    Type -->|thinking| AssistantThink["AssistantThinkingMessage"]
    Type -->|tool_result| UserToolResult["UserToolResultMessage"]
    Type -->|collapsed| CollapsedRead["CollapsedReadSearchContent"]
    Type -->|system| SystemText["SystemTextMessage"]
    Type -->|attachment| Attachment["AttachmentMessage"]

    UserText --> PlanMsg["UserPlanMessage"]
    UserText --> BashInput["UserBashInputMessage"]
    UserText --> BashOutput["UserBashOutputMessage"]
    UserText --> Command["UserCommandMessage"]
    UserText --> Prompt["UserPromptMessage"]
    UserText --> Image["UserImageMessage"]
    UserText --> Teammate["UserTeammateMessage"]
    UserText --> Memory["UserMemoryInputMessage"]
    UserText --> Resource["UserResourceUpdateMessage"]
    UserText --> Notification["UserAgentNotificationMessage"]

    AssistantTool --> FindTool["findToolByName"]
    FindTool --> Validate["tool.inputSchema.safeParse"]
    Validate --> GetDisplay["tool.userFacingName()"]
    GetDisplay --> ToolLoader["ToolUseLoader 动画"]

    UserToolResult --> Success["UserToolSuccessMessage"]
    UserToolResult --> Error["UserToolErrorMessage"]
    UserToolResult --> Reject["UserToolRejectMessage"]
    UserToolResult --> Cancel["UserToolCanceledMessage"]

    classDef dispatcher fill:#4A90D9,color:#fff
    classDef type fill:#F5A623,color:#fff
    classDef component fill:#7ED321,color:#fff
    classDef subcomponent fill:#B8E986,color:#333
    classDef process fill:#BD10E0,color:#fff

    class Message dispatcher
    class Type type
    class UserText,AssistantText,AssistantTool,AssistantThink,UserToolResult,CollapsedRead,SystemText,Attachment component
    class PlanMsg,BashInput,BashOutput,Command,Prompt,Image,Teammate,Memory,Resource,Notification,Success,Error,Reject,Cancel subcomponent
    class FindTool,Validate,GetDisplay,ToolLoader process
```

---

## 5. 输入组件

### 5.1 PromptInput

**目录**: `src/components/PromptInput/`

**主要文件**：
- `PromptInput.tsx` - 主输入组件
- `PromptInputFooter.tsx` - 输入框底部区域
- `PromptInputFooterLeftSide.tsx` - 底部左侧（模式指示等）
- `PromptInputFooterSuggestions.tsx` - 底部建议提示
- `PromptInputHelpMenu.tsx` - 帮助菜单
- `PromptInputModeIndicator.tsx` - 输入模式指示器
- `PromptInputQueuedCommands.tsx` - 队列命令显示
- `ShimmeredInput.tsx` - 带闪光效果的输入框
- `inputModes.ts` - 输入模式定义
- `inputPaste.ts` - 粘贴处理

**功能**：
- 多行文本输入（`BaseTextInput` / `VimTextInput`）
- 命令检测（`inputModes.ts` 定义输入模式）
- 自动补全（通过 `useTypeahead` hook）
- 历史记录导航（通过 `useArrowKeyHistory` hook）
- Vim 模式支持（`VimTextInput`）
- 语音输入指示器（`VoiceIndicator.tsx`）
- 文件粘贴处理（`inputPaste.ts`）

### 5.2 建议系统

**文件**: `src/hooks/useTypeahead.tsx`、`src/components/ContextSuggestions.tsx`

**建议来源**：
- 斜杠命令补全（`src/hooks/useMergedCommands.ts`）
- 文件路径补全（`src/hooks/fileSuggestions.ts`）
- 上下文建议（`ContextSuggestions.tsx`）
- 统一建议聚合（`src/hooks/unifiedSuggestions.ts`）
- Prompt 建议（`src/hooks/usePromptSuggestion.ts`）

---

## 6. 权限对话框

**目录**: `src/components/permissions/`

### 6.1 权限请求架构

权限对话框由以下核心组件组成：
- `PermissionDialog.tsx` - 布局容器（圆角顶部边框，标题 + 内容区）
- `PermissionRequest.tsx` - 权限请求入口，路由到具体权限类型
- `PermissionPrompt.tsx` - 权限操作按钮（Allow/Deny/Always Allow）
- `PermissionRequestTitle.tsx` - 权限请求标题渲染
- `PermissionExplanation.tsx` - 权限说明文本
- `PermissionRuleExplanation.tsx` - 规则解释
- `PermissionDecisionDebugInfo.tsx` - 调试信息（verbose 模式）

### 6.2 权限类型组件

每种工具类型有专门的权限请求组件，处理各自的输入展示和规则匹配：

| 组件 | 对应工具 |
|------|---------|
| `BashPermissionRequest/` | Bash 命令执行 |
| `FilePermissionDialog/` | 文件操作 |
| `FileEditPermissionRequest` | 文件编辑 |
| `FileWritePermissionRequest` | 文件写入 |
| `FilesystemPermissionRequest` | 文件系统操作 |
| `SedEditPermissionRequest` | Sed 编辑 |
| `NotebookEditPermissionRequest` | Notebook 编辑 |
| `PowerShellPermissionRequest` | PowerShell 命令 |
| `ComputerUseApproval/` | Computer Use 操作 |
| `SkillPermissionRequest` | Skill 执行 |
| `WebFetchPermissionRequest` | Web 请求 |
| `AskUserQuestionPermissionRequest/` | 用户提问 |
| `EnterPlanModePermissionRequest` | 进入计划模式 |
| `ExitPlanModePermissionRequest` | 退出计划模式 |
| `SandboxPermissionRequest.tsx` | 沙箱权限 |
| `FallbackPermissionRequest.tsx` | 默认兜底 |

### 6.3 权限模式

权限模式由 `PermissionMode` 类型管理，通过 `toolPermission/` hooks 目录下的子模块处理：
- `handlers/agents.ts` - Agent 相关权限处理
- `handlers/auth.ts` - 认证权限
- `handlers/autoMode.ts` - 自动模式
- `handlers/mcp.tsx` - MCP 相关权限
- `handlers/plugins.ts` - 插件权限
- `PermissionContext.ts` - 权限上下文创建
- `permissionLogging.ts` - 权限决策日志

---

## 7. 加载指示器

### 7.1 Spinner 组件

**文件**: `src/components/Spinner.tsx`（主组件）、`src/components/Spinner/`（子模块）

Spinner 是终端 UI 中最复杂的组件之一，集成了动画、任务状态显示和多种视觉效果。

**子模块**：
- `SpinnerAnimationRow.tsx` - 动画行（包含旋转字符、shimmer、glow 效果）
- `SpinnerGlyph.tsx` - 旋转字符渲染（支持 reduced motion）
- `GlimmerMessage.tsx` - 文本闪光效果
- `ShimmerChar.tsx` / `FlashingChar.tsx` - 逐字闪光动画
- `TeammateSpinnerLine.tsx` / `TeammateSpinnerTree.tsx` - Teammate 任务状态树
- `useShimmerAnimation.ts` - shimmer 动画 Hook
- `useStalledAnimation.ts` - 停顿检测（长时间无响应时视觉变化）
- `utils.ts` - 颜色插值、字符集获取

**SpinnerMode 类型**：定义于 `types.ts`（编译产物中内联），默认初始值为 `'responding'`。

### Spinner 组件结构

```mermaid
graph TD
    Spinner["Spinner<br/>主组件"] --> Animation["SpinnerAnimationRow<br/>动画行"]
    Spinner --> Glimmer["GlimmerMessage<br/>文本闪光效果"]
    Spinner --> Stalled["useStalledAnimation<br/>停顿检测"]

    Animation --> Glyph["SpinnerGlyph<br/>旋转字符渲染"]
    Animation --> Shimmer["ShimmerChar<br/>逐字闪光动画"]
    Animation --> Flash["FlashingChar<br/>闪烁字符"]
    Animation --> Utils["utils.ts<br/>颜色插值/字符集"]

    Glyph --> ReducedMotion["支持 reduced motion"]

    Spinner --> TeammateLine["TeammateSpinnerLine<br/>Teammate 任务状态"]
    Spinner --> TeammateTree["TeammateSpinnerTree<br/>Teammate 状态树"]

    Spinner --> ShimmerHook["useShimmerAnimation<br/>shimmer 动画 Hook"]

    classDef main fill:#4A90D9,color:#fff
    classDef sub fill:#7ED321,color:#fff
    classDef util fill:#F5A623,color:#fff

    class Spinner main
    class Animation,Glimmer,Stalled,TeammateLine,TeammateTree,ShimmerHook sub
    class Glyph,Shimmer,Flash,Utils,ReducedMotion util
```

### 7.2 活动描述

**文件**: `src/Tool.ts` 中的 `getActivityDescription` 方法

工具可以定义 `getActivityDescription()` 返回人类可读的活动描述，用于 Spinner 显示：

```typescript
getActivityDescription?(
  input: Partial<z.infer<Input>> | undefined,
): string | null

// 示例:
// "Reading src/foo.ts"
// "Running bun test"
// "Searching for pattern"
```

---

## 8. 设置面板

**目录**: `src/components/Settings/`

**文件**：
- `Settings.tsx` - 设置面板主组件
- `Config.tsx` - 配置编辑
- `Status.tsx` - 状态信息显示
- `Usage.tsx` - 用量统计

**功能**：
- 模型选择（`ModelPicker.tsx` 在 components 根目录）
- 权限模式切换
- 主题设置（`ThemePicker.tsx`）
- 输出风格选择（`OutputStylePicker.tsx`）
- MCP 服务器管理

---

## 9. 品牌组件

**目录**: `src/components/LogoV2/`

**组件**：
- `LogoV2.tsx` - Claude 品牌 Logo
- `CondensedLogo.tsx` - 紧凑版 Logo
- `WelcomeV2.tsx` - 欢迎屏幕
- `AnimatedClawd.tsx` / `AnimatedAsterisk.tsx` - 动画 Logo
- `Clawd.tsx` - Clawd 吉祥物
- `Feed.tsx` / `FeedColumn.tsx` / `feedConfigs.tsx` - Feed 布局
- `ChannelsNotice.tsx` / `Opus1mMergeNotice.tsx` - 功能公告

---

## 10. React Hooks

### 10.1 权限检查钩子

**文件**: `src/hooks/useCanUseTool.tsx`

核心权限检查 Hook，返回 `CanUseToolFn` 函数。处理流程：
1. 调用 `hasPermissionsToUseTool` 检查权限规则
2. 如果允许，记录决策并放行
3. 如果拒绝，展示权限对话框等待用户决策
4. 支持分类器自动审批（`consumeSpeculativeClassifierCheck`）
5. 支持 forceDecision 跳过检查

### 权限检查流程

```mermaid
flowchart TD
    Start["工具调用请求"] --> Check["useCanUseTool<br/>hasPermissionsToUseTool"]
    Check --> Allowed{"是否允许?"}

    Allowed -->|是| Log["记录决策"]
    Log --> Pass["放行执行"]

    Allowed -->|否| Dialog["展示权限对话框"]
    Dialog --> User{"用户决策"}

    User -->|Allow| Pass
    User -->|Deny| Reject["拒绝执行"]
    User -->|Always Allow| Always["创建规则"]
    Always --> Pass

    Check --> Classifier["分类器自动审批?<br/>consumeSpeculativeClassifierCheck"]
    Classifier -->|是| Pass
    Classifier -->|否| Check

    Check --> Force{"forceDecision?"}
    Force -->|是| Pass
    Force -->|否| Check

    classDef start fill:#4A90D9,color:#fff
    classDef decision fill:#F5A623,color:#fff
    classDef action fill:#7ED321,color:#fff
    classDef reject fill:#D0021B,color:#fff

    class Start start
    class Check,Classifier,Force,Allowed,User decision
    class Log,Pass,Always action
    class Reject reject
```

### 10.2 桥接连接钩子

**文件**: `src/hooks/useReplBridge.tsx`

管理 REPL Bridge（远程控制）连接。功能：
- 监听 `AppState.replBridgeEnabled` 状态变化
- Bridge 启用/禁用时自动初始化/拆卸连接
- 处理来自 claude.ai 的入站消息（注入到 REPL 队列）
- 连续初始化失败超过 3 次后停止重试
- 失败后 10 秒自动清除错误状态

### 10.3 通知钩子

**目录**: `src/hooks/notifs/`

提供各种场景的通知：
- `useStartupNotification` - 启动通知
- `useRateLimitWarningNotification` - 速率限制警告
- `useFastModeNotification` - 快速模式通知
- `usePluginInstallationStatus` - 插件安装状态
- `useDeprecationWarningNotification` - 弃用警告
- `useIDEStatusIndicator` - IDE 连接状态
- `useLspInitializationNotification` - LSP 初始化状态
- `useModelMigrationNotifications` - 模型迁移通知
- `useMcpConnectivityStatus` - MCP 连接状态

### 10.4 工具权限钩子

**目录**: `src/hooks/toolPermission/`

- `handlers/agents.ts` - Agent 权限处理
- `handlers/auth.ts` - 认证权限
- `handlers/autoMode.ts` - 自动模式处理
- `handlers/mcp.tsx` - MCP 权限
- `handlers/plugins.ts` - 插件权限
- `handlers/coordinatorHandler.ts` - Coordinator 任务权限
- `handlers/interactiveHandler.ts` - 交互式权限
- `handlers/swarmWorkerHandler.ts` - Swarm Worker 权限
- `PermissionContext.ts` - 创建权限上下文
- `permissionLogging.ts` - 权限决策日志

### 10.5 其他重要 Hooks

**输入相关**：
- `useTextInput.ts` - 文本输入管理
- `useVimInput.ts` - Vim 模式输入
- `usePasteHandler.ts` - 粘贴处理
- `useInputBuffer.ts` - 输入缓冲区

**导航/滚动**：
- `useVirtualScroll.ts` - 虚拟滚动（配合 VirtualMessageList）
- `useTerminalSize.ts` - 终端尺寸监听

**IDE 集成**：
- `useIDEIntegration.tsx` - IDE 集成主 Hook
- `useIdeConnectionStatus.ts` - 连接状态
- `useIdeSelection.ts` - IDE 选区
- `useDiffInIDE.ts` - Diff 在 IDE 中展示

**任务/Agent**：
- `useTasksV2.ts` - 任务列表管理
- `useTaskListWatcher.ts` - 任务列表变化监听
- `useSwarmInitialization.ts` - Swarm 初始化

---

## 11. 主题系统

**文件**: `src/utils/theme.ts`

### 11.1 主题配置

**可用主题**（`ThemeName` 类型）：
- `dark` - 暗色主题
- `light` - 亮色主题
- `light-daltonized` - 亮色色盲友好
- `dark-daltonized` - 暗色色盲友好
- `light-ansi` - 亮色 ANSI 兼容
- `dark-ansi` - 暗色 ANSI 兼容

**主题设置**（`ThemeSetting` 类型）：`'auto'` 跟随系统 + 上述 6 个具体主题

### 11.2 主题颜色结构

`Theme` 类型包含几十个语义化颜色字段，使用 RGB 字符串值确保终端一致性：

```typescript
type Theme = {
  // 品牌色
  claude: string          // Claude 橙
  claudeShimmer: string   // 品牌色闪光变体
  // 权限色
  permission: string
  permissionShimmer: string
  // 状态色
  success: string
  error: string
  warning: string
  warningShimmer: string
  // UI 色彩
  text: string
  inverseText: string
  inactive: string
  subtle: string
  suggestion: string
  promptBorder: string
  // Diff 色
  diffAdded: string
  diffRemoved: string
  diffAddedWord: string
  diffRemovedWord: string
  // Agent 色（子代理专用）
  red_FOR_SUBAGENTS_ONLY: string
  blue_FOR_SUBAGENTS_ONLY: string
  // ... 更多语义化颜色
}
```

每个颜色都有对应的 `Shimmer` 变体，用于 Spinner 动画效果。Agent 颜色字段使用 `_FOR_SUBAGENTS_ONLY` 后缀，通过命名约定限制使用范围。

### 主题系统结构

```mermaid
classDiagram
    class Theme {
        +string claude
        +string claudeShimmer
        +string permission
        +string permissionShimmer
        +string success
        +string error
        +string warning
        +string warningShimmer
        +string text
        +string inverseText
        +string inactive
        +string subtle
        +string suggestion
        +string promptBorder
        +string diffAdded
        +string diffRemoved
        +string diffAddedWord
        +string diffRemovedWord
        +string red_FOR_SUBAGENTS_ONLY
        +string blue_FOR_SUBAGENTS_ONLY
    }

    class ThemeName {
        <<enumeration>>
        dark
        light
        light-daltonized
        dark-daltonized
        light-ansi
        dark-ansi
    }

    class ThemeSetting {
        <<enumeration>>
        auto
        dark
        light
        light-daltonized
        dark-daltonized
        light-ansi
        dark-ansi
    }

    class ThemeProvider {
        +提供主题上下文
        +渲染子组件
    }

    ThemeProvider --> ThemeName : 使用
    ThemeProvider --> Theme : 提供
    ThemeSetting --> ThemeName : 包含 auto +
```

---

## 12. 状态管理

### 12.1 AppStateStore

**文件**: `src/state/AppStateStore.ts`

AppState 是全局状态的类型定义，字段非常丰富（100+ 字段），主要分组：

```typescript
type AppState = DeepImmutable<{
  // 配置
  settings: SettingsJson
  verbose: boolean
  mainLoopModel: ModelSetting
  mainLoopModelForSession: ModelSetting

  // UI 状态
  statusLineText: string | undefined
  expandedView: 'none' | 'tasks' | 'teammates'
  isBriefOnly: boolean

  // 权限
  toolPermissionContext: ToolPermissionContext

  // Bridge（远程控制）
  replBridgeEnabled: boolean
  replBridgeConnected: boolean
  replBridgeSessionActive: boolean
  replBridgeError: string | undefined
  // ... 更多 Bridge 状态字段

  // 远程会话
  remoteSessionUrl: string | undefined
  remoteConnectionStatus: 'connecting' | 'connected' | 'reconnecting' | 'disconnected'

  // Agent/Swarm
  selectedIPAgentIndex: number
  viewSelectionMode: 'none' | 'selecting-agent' | 'viewing-agent'

  // 其他
  spinnerTip?: string
  kairosEnabled: boolean
  // ...
}> & {
  // 可变部分（排除在 DeepImmutable 之外）
  tasks: { [taskId: string]: TaskState }
  agentNameRegistry: Map<string, AgentId>
  mcp: {
    clients: MCPServerConnection[]
    tools: Tool[]
    commands: Command[]
    resources: Record<string, ServerResource[]>
    pluginReconnectKey: number
  }
  plugins: { enabled: LoadedPlugin[]; disabled: LoadedPlugin[]; /* ... */ }
}
```

### 12.2 Store 与 Context

**文件**: `src/state/AppState.tsx`、`src/state/store.ts`

状态管理采用外置 Store 模式（非 useState），通过 `createStore()` 创建：

```typescript
// AppStateProvider 内部
const [store] = useState(() => createStore(initialState, onChangeAppState))
```

`AppStateProvider` 提供的 Context 层级：
```text
AppStateProvider
├── AppStoreContext (提供 AppStateStore 实例)
├── HasAppStateContext (防止嵌套)
├── MailboxProvider (消息邮箱)
└── VoiceProvider (语音模式，仅内部构建)
```

### 12.3 状态订阅

使用 selector 模式避免不必要的重渲染：

```typescript
// 订阅单个字段
const verbose = useAppState(s => s.verbose)
const model = useAppState(s => s.mainLoopModel)

// 直接访问 store
const store = useAppStateStore()
const state = store.getState()
store.setState(updater)
```

### 状态管理架构

```mermaid
graph TD
    AppStateProvider["AppStateProvider"]

    AppStateProvider --> AppStoreContext["AppStoreContext<br/>提供 AppStateStore 实例"]
    AppStateProvider --> HasAppStateContext["HasAppStateContext<br/>防止嵌套"]
    AppStateProvider --> MailboxProvider["MailboxProvider<br/>消息邮箱"]
    AppStateProvider --> VoiceProvider["VoiceProvider<br/>语音模式"]

    AppStoreContext --> UseAppState["useAppState<br/>selector 模式订阅"]
    AppStoreContext --> UseAppStateStore["useAppStateStore<br/>直接访问 store"]

    UseAppState --> Verbose["verbose 字段"]
    UseAppState --> Model["mainLoopModel 字段"]

    UseAppStateStore --> GetState["store.getState()"]
    UseAppStateStore --> SetState["store.setState(updater)"]

    classDef provider fill:#4A90D9,color:#fff
    classDef context fill:#7ED321,color:#fff
    classDef hook fill:#F5A623,color:#fff
    classDef field fill:#B8E986,color:#333

    class AppStateProvider provider
    class AppStoreContext,HasAppStateContext,MailboxProvider,VoiceProvider context
    class UseAppState,UseAppStateStore hook
    class Verbose,Model,GetState,SetState field
```

---

## 13. CLI 传输模式

```mermaid
flowchart TD
    subgraph Interactive["交互模式 (Interactive)"]
        I1["用户输入"] --> I2["REPL"]
        I2 --> I3["React/Ink 渲染 UI"]
        I3 --> I4["显示结果"]
    end

    subgraph SDK["SDK 模式"]
        S1["API 请求"] --> S2["QueryEngine"]
        S2 --> S3["结构化 JSON 输出"]
        S3 --> S4["SDK 消费者"]
    end

    subgraph Print["打印模式 (Print)"]
        P1["提示"] --> P2["执行"]
        P2 --> P3["纯文本输出"]
        P3 --> P4["退出"]
    end

    subgraph Remote["远程模式 (Remote/CCR)"]
        R1["CCR 客户端"] --> R2["WebSocket/SSE 传输"]
        R2 --> R3["远程 daemon"]
        R3 --> R4["事件流"]
    end

    classDef mode fill:#4A90D9,color:#fff
    class I1,I2,I3,I4,S1,S2,S3,S4,P1,P2,P3,P4,R1,R2,R3,R4 mode
```

### 13.1 交互模式 (Interactive)

使用 `src/screens/REPL.tsx` 作为主屏幕组件。

### 13.2 SDK 模式

入口点：`src/entrypoints/sdk/`，通过 `HybridTransport` 实现双向通信。

### 13.3 打印模式 (Print)

处理文件：`src/cli/print.ts`，适用于脚本集成。

### 13.4 远程模式 (Remote/CCR)

使用 `WebSocketTransport` 或 `SSETransport`，支持 `ccrClient` 接入。

---

**下一步**: [步骤7 - 设计模式和最佳实践总结 →](./07-ClaudeCode-设计模式和最佳实践.md)
