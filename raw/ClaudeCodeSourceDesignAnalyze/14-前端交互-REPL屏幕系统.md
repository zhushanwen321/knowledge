# 14-前端交互-REPL屏幕系统

> REPL主界面(5005行) + 交互循环 + 状态同步 + 终端内IDE体验

---

## 系统概述

Claude Code 的 REPL 不是简单的"读取-求值-打印循环"。它是一个运行在终端内的**完整单页应用(SPA)**，使用 React + Ink 在 ANSI 终端中构建出图形级的交互体验。

**REPL 管理的状态维度**：
- 消息流（用户/助手/工具调用/进度/权限请求）
- 加载状态（查询中/远程会话/后台任务）
- 输入状态（多行/Vim模式/自动补全/历史记录）
- 权限对话框队列
- 屏幕模式（prompt vs transcript）
- 团队代理（Swarm）
- 远程桥接（BRIDGE_MODE）

---

## 系统架构设计

### 分层架构

```mermaid
graph TD
    A["AlternateScreen<br/>(alt buffer, 终端全屏控制)"] --> B["KeybindingSetup<br/>(快捷键上下文提供者)"]
    B --> C["FullscreenLayout"]
    C --> D["ScrollBox<br/>(虚拟滚动容器)"]
    D --> E["Messages / VirtualMessageList"]
    C --> F["bottom: Spinner + PromptInput"]
    C --> G["overlay: PermissionRequest"]
    C --> H["modal: 本地JSX命令对话框"]

    style A fill:#e1f5fe
    style B fill:#e1f5fe
    style C fill:#e1f5fe
    style D fill:#e1f5fe
    style E fill:#f3e5f5
    style F fill:#f3e5f5
    style G fill:#f3e5f5
    style H fill:#f3e5f5
```

### 核心数据流

```mermaid
flowchart LR
    A["用户输入"] --> B["onSubmit"]
    B --> C["handlePromptSubmit"]
    C --> D["processUserInput"]
    D --> E["queryGuard.reserve()"]
    E --> F["query() [generator]"]
    F --> G["handleMessageFromStream<br/>(onQueryEvent)"]
    G --> H["setMessages"]
    H --> I["Messages 渲染"]

    style A fill:#e8f5e9
    style I fill:#fff3e0
```

---

## 核心模块详解

### 模块1: QueryGuard - 三态同步状态机

**文件**: `src/utils/QueryGuard.ts`

**解决的问题**: 用户快速连按两次 Enter，或 Ctrl+C 后立即重新提交——导致双重 API 调用或状态泄漏。

```typescript
// 三态: idle → dispatching → running
// idle → dispatching        (reserve)           队列处理器预留
// dispatching → running     (tryStart)          查询真正开始
// idle → running            (tryStart)          直接用户提交（跳过队列）
// dispatching → idle        (cancelReservation) 队列为空时取消预留
// running → idle            (end / forceEnd)
```

**精妙之处**：
- **generation 计数器**防止过时 finally 块执行错误的清理
- `useSyncExternalStore` 集成使 React 精确感知状态变化
- `isActive` 属性始终同步，不受 React 渲染调度影响

**QueryGuard 三态状态机**:

```mermaid
stateDiagram-v2
    [*] --> idle

    idle --> dispatching: reserve()\n队列处理器预留
    dispatching --> running: tryStart()\n查询真正开始
    idle --> running: tryStart()\n直接用户提交(跳过队列)
    dispatching --> idle: cancelReservation()\n队列为空时取消预留
    running --> idle: end() / forceEnd()

    note right of idle
        初始状态
        等待用户输入
    end note

    note right of dispatching
        队列已预留
        等待查询开始
    end note

    note right of running
        查询执行中
        generation计数器跟踪
    end note
```

### 模块2: 消息同步 - 双缓冲 + 延迟渲染

```typescript
// messagesRef 是同步真相源 (synchronous source of truth)
// 采用了 Zustand 模式：ref 是真相源，React state 是渲染投影
const messagesRef = useRef(messages);

// setMessages 包装器：立即更新 ref，再通知 React
// 所有写入都先对 ref 做急切求值，然后把计算结果（非函数）交给 React
// 这使 rawSetMessages 批处理变为 last-write-wins，且最后一笔写入必然正确
const setMessages = useCallback((action) => {
    const next = typeof action === 'function' ? action(messagesRef.current) : action;
    messagesRef.current = next;  // 同步！
    rawSetMessages(next);         // 异步批处理
}, []);

// deferredMessages 用于渲染 —— 以 transition 优先级让步保持输入响应性
const deferredMessages = useDeferredValue(messages);
```

**消息同步 - 双缓冲机制**:

```mermaid
graph LR
    A["用户/系统输入"] --> B["setMessages wrapper"]
    B --> C["messagesRef.current = next<br/>(同步! 真相源)"]
    C --> D["rawSetMessages(next)<br/>(异步批处理)"]
    C -.-> E["React State 更新"]
    E --> F["useDeferredValue"]
    F --> G["deferredMessages<br/>(渲染用)"]
    C --> G

    style C fill:#ffcdd2
    style D fill:#ffe0b2
    style G fill:#c8e6c9

    classDef sync fill:#ffcdd2,stroke:#f44336,stroke-width:2px
    classDef async fill:#ffe0b2,stroke:#ff9800,stroke-width:2px
    classDef render fill:#c8e6c9,stroke:#4caf50,stroke-width:2px
```

**关键设计**:
- `messagesRef` 是同步真相源 (synchronous source of truth)
- `useDeferredValue` 以 React transition 优先级让步保持输入响应性
- 所有写入先同步更新 ref，再异步通知 React

**解决的问题**: 长消息追加导致 UI 卡顿。当 Claude 一次性返回大量文本时，`useDeferredValue` 以 React transition 优先级处理更新，使协调器在每 5ms 的渲染时间片后让步给用户输入事件，确保输入框保持响应。

### 模块3: 命令队列 - 三级优先级

**文件**: `src/utils/messageQueueManager.ts`

所有输入源（用户键入、任务通知、权限孤儿消息、桥接远程消息）都经过同一个队列。

**三级优先级**：
- `'now'` — 立即处理
- `'next'` — 用户输入（优先于系统消息）
- `'later'` — 任务通知

**关键设计**: 模块级 store + `useSyncExternalStore`，绕过 React Context 的传播延迟。`print.ts` 的流式循环可以直接调用 `getCommandQueue()` 而不需要 React。

**命令队列三级优先级**:

```mermaid
graph LR
    A["'now'<br/>立即处理"] --> D[命令队列处理器]
    B["'next'<br/>用户输入<br/>(优先于系统消息)"] --> D
    C["'later'<br/>任务通知"] --> D
    D --> E["按优先级排序执行"]

    style A fill:#f44336,color:#fff
    style B fill:#ff9800
    style C fill:#4caf50,color:#fff
    style D fill:#2196f3,color:#fff
```

### 模块4: PromptInput 输入组件 (2,338行)

**文件**: `src/components/PromptInput/PromptInput.tsx`

集成：
- **Vim 模式**: 完整的 normal/insert 模式切换
- **历史记录导航**: 分块加载（HISTORY_CHUNK_SIZE=10），按模式过滤
- **输入缓冲**: 支持撤销（undo），防抖防止快速按键重复
- **图片粘贴**: 从剪贴板获取图片
- **多行输入**: 光标位置跟踪
- **自动补全**: Shell 历史、目录、命令补全
- **模式切换**: prompt / bash / agent 模式（`!` 前导字符切换）
- **10+ 种对话框**: ModelPicker、FastModePicker、HistorySearchDialog 等

### 模块5: 屏幕模式切换 - prompt vs transcript

**Prompt 模式**（默认）：
- 正常对话视图
- 虚拟滚动或 30 条消息上限

**Transcript 模式**（`ctrl+o` 进入）：
- 完整的不可变消息快照
- 搜索功能（`/` 进入，`n/N` 导航）
- `v` 键导出到编辑器（`$VISUAL`/`$EDITOR`）
- `[` 键强制转储模式

**精妙设计**：
```typescript
// 终端宽度变化时自动废弃搜索缓存
React.useEffect(() => {
    if (prevColsRef.current !== transcriptCols) {
        setSearchOpen(false);
        setSearchQuery('');
        jumpRef.current?.disarmSearch();
    }
}, [transcriptCols]);
```

### 模块6: REPL Bridge - 远程桥接

**文件**: `src/hooks/useReplBridge.tsx`

允许从 claude.ai 远程控制本地 Claude Code：
- 入站消息通过 `enqueue()` 注入命令队列
- 权限请求双向转发
- 沙箱权限的竞争处理：本地和远程都弹，先响应者取消另一个
- **连续失败熔断**: 3 次初始化失败后永久停止重试（曾观测到单日 2,879 次 401）

---

## 深度分析：什么设计解决了什么问题

### 设计1: QueryGuard 解决 React 异步批处理竞态

**问题**: React state 更新是异步批处理的，但查询生成器和权限检查需要同步读取当前状态。

**方案**: `messagesRef` + `setMessages` 包装器模式。所有写入都立即同步更新 ref。QueryGuard 的 `tryStart()` 支持从 `idle` 直接跳到 `running`（直接用户提交路径，跳过队列的 `dispatching` 阶段）。

**如果不这样设计**：用户快速提交两个 prompt，第二个可能读到第一个还没更新的旧状态，导致消息丢失。

### 设计2: 对话框焦点管理 - 优先级链

```mermaid
graph TD
    A["退出流程"] --> B["消息选择器"]
    B --> C["输入抑制检查<br/>(isPromptInputActive)"]
    C --> D["沙箱权限"]
    D --> E["工具权限<br/>(需动画允许)"]
    E --> F["提示对话框"]
    F --> G["Worker沙箱"]
    G --> H["Elicitation"]
    H --> I["成本阈值"]
    I --> J["空闲返回"]
    J --> K["Ultraplan选择"]
    K --> L["Ultraplan启动"]
    L --> M["IDE Onboarding"]
    M --> N["模型切换"]
    N --> O["Undercover提示"]
    O --> P["Effort提示"]
    P --> Q["Remote提示"]
    Q --> R["LSP推荐"]
    R --> S["插件提示"]
    S --> T["Desktop Upsell"]

    style A fill:#f44336,color:#fff
    style C fill:#ff9800
    style T fill:#4caf50,color:#fff
```

**输入抑制机制**: 用户正在打字时不弹出任何对话框（`isPromptInputActive` 为 true 时 `getFocusedInputDialog` 返回 `undefined`），1500ms 无按键后恢复。

### 设计3: 未见消息分隔线

- 首次滚动离开底部时快照 `scrollHeight` 和消息计数
- 显示 "N new messages" 药丸按钮
- 提交或滚动到底部时重新固定（repin）

**未见消息分隔线 - 滚动状态机**:

```mermaid
stateDiagram-v2
    [*] --> 底部固定

    底部固定 --> 快照状态: 首次滚动离开底部<br/>快照 scrollHeight 和消息计数
    快照状态 --> 显示药丸: 显示 "N new messages" 按钮
    显示药丸 --> 底部固定: 提交或滚动到底部<br/>重新固定 (repin)

    note right of 底部固定
        用户在消息底部
        无新消息提示
    end note

    note right of 快照状态
        记录当前滚动位置
        和消息数量
    end note

    note right of 显示药丸
        pillVisible 通过
        useSyncExternalStore
        直接订阅 ScrollBox
    end note
```

**性能关键设计**: `pillVisible` 通过 `useSyncExternalStore` 直接订阅 ScrollBox，每条滚动帧不会重新渲染 REPL。

### 设计4: 内存管理策略

REPL 用了多种手段控制内存：
- **虚拟滚动**: `VirtualMessageList` 只渲染视口内的消息
- **延迟渲染**: `useDeferredValue` 在流式传输时让步
- **冻结快照**: Transcript 模式存储 `messagesLength` 而非克隆数组
- **ephemeral progress 替换**: 每秒进度 tick 只保留最新一条（观测到 13k+ 条、转录 120MB）。只有 `sleep_progress` / `bash_progress` 等同类 tick 做替换，`agent_progress` / `hook_progress` / `skill_progress` 不替换（各自携带 UI 需要的不同状态）
- **LRU 缓存**: 文件状态缓存限制 100 条目

---

## 与竞品对比

| 特性 | Claude Code REPL | Aider | Open Interpreter |
|------|-----------------|-------|-----------------|
| 虚拟滚动 | 是 (VirtualMessageList) | 无 | 无 |
| Vim 模式 | 完整实现 | 无 | 无 |
| 多模型切换 | 内联 ModelPicker | 命令行 | 无 |
| 权限对话框 | 内联 + 队列 | 无 | 无 |
| 远程桥接 | BRIDGE_MODE | 无 | 无 |
| 团队代理 | Swarm | 无 | 无 |
| 转录搜索 | `/` + `n/N` + 索引 | 无 | 无 |
| 输入抑制 | 1500ms 延迟弹窗 | N/A | N/A |
| 命令队列 | 三级优先级 | 无 | 无 |

**核心差异**: Claude Code REPL 不是简单的 REPL，而是一个**完整的终端内 IDE**。虚拟滚动、搜索、Vim 模式、权限队列、远程桥接——这些在图形 IDE 中都是独立组件/窗口，Claude Code 在 80x24 的字符网格中实现了同等体验。

---

## 相关文档

- [13-前端交互-CLI系统.md](./13-前端交互-CLI系统.md)
- [15-前端交互-ReactUI组件系统.md](./15-前端交互-ReactUI组件系统.md)
- [18-前端交互-输入系统.md](./18-前端交互-输入系统.md)
- [03-核心系统-Agent循环系统.md](./03-核心系统-Agent循环系统.md)
