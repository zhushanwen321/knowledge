# 16-前端交互-ReactHooks系统

> ~135 个 Hooks + 四级权限管道 + 虚拟滚动 + 命令队列

---

## 系统概述

ReactHooks 系统是 Claude Code 前端交互的核心基础设施，提供了约 135 个 Hooks（hooks/ 目录 104 个文件 + 组件/ink/keybindings 等目录 31 个），用于状态管理、权限检查、命令队列、桥接连接等。

**Hook 分层**：
1. **Infrastructure**: `useSyncExternalStore`、`useDeferredValue`、ink 内置 hooks（use-input、use-stdin 等）
2. **Core Engine**: `useCanUseTool`、`useVirtualScroll`、`useCommandQueue`、`useReplBridge`
3. **Integration**: `useSessionBackgrounding`、`useIDEIntegration`、`useVoiceIntegration`、`useInboxPoller`
4. **Feature**: `useTypeahead`（1384 行，最大 hook）、`useHistorySearch`、`useVoice` 等 UI 层 Hooks

**规模 Top 10**：

| Hook | 行数 | 职责 |
|------|------|------|
| useTypeahead | 1384 | 斜杠命令/文件自动补全 |
| useVoice | 1144 | 语音输入 |
| useInboxPoller | 969 | 消息轮询 |
| fileSuggestions | 811 | 文件建议 |
| useReplBridge | 722 | 远程控制桥接 |
| useVirtualScroll | 721 | 虚拟滚动 |
| useVoiceIntegration | 676 | 语音集成 |
| useRemoteSession | 605 | 远程会话 |
| useTextInput | 529 | 文本输入 |
| useDiffInIDE | 379 | IDE diff |

### Hook 分层架构

```mermaid
graph TD
    subgraph Layer1[Layer 1: Infrastructure]
        A1[useSyncExternalStore]
        A2[useDeferredValue]
        A3[ink内置: use-input]
        A4[ink内置: use-stdin]
    end

    subgraph Layer2[Layer 2: Core Engine]
        B1[useCanUseTool<br/>四级权限决策]
        B2[useVirtualScroll<br/>虚拟滚动]
        B3[useCommandQueue<br/>命令队列]
        B4[useReplBridge<br/>远程控制桥接]
    end

    subgraph Layer3[Layer 3: Integration]
        C1[useSessionBackgrounding]
        C2[useIDEIntegration]
        C3[useVoiceIntegration]
        C4[useInboxPoller]
    end

    subgraph Layer4[Layer 4: Feature UI]
        D1[useTypeahead<br/>1384行-最大Hook]
        D2[useHistorySearch]
        D3[useVoice]
    end

    Layer1 --> Layer2
    Layer2 --> Layer3
    Layer3 --> Layer4

    style Layer1 fill:#e1f5fe
    style Layer2 fill:#b3e5fc
    style Layer3 fill:#81d4fa
    style Layer4 fill:#4fc3f7
```

### Hooks 代码规模对比

```mermaid
gantt
    title Hooks 代码规模对比 (行数)
    dateFormat  X
    axisFormat %s

    section Top Hooks
    useTypeahead       :0, 1384
    useVoice           :0, 1144
    useInboxPoller     :0, 969
    fileSuggestions    :0, 811
    useReplBridge      :0, 722
    useVirtualScroll   :0, 721
    useVoiceIntegration:0, 676
    useRemoteSession   :0, 605
    useTextInput       :0, 529
    useDiffInIDE       :0, 379
```

---

## 核心模块详解

### useCanUseTool - 四级权限决策管道

实现四级权限决策：
1. **配置级**（`hasPermissionsToUseTool`）：alwaysAllow/alwaysDeny/alwaysAsk 规则匹配
2. **协调器级**（`coordinatorHandler`）：后台 worker 的 hook + classifier 检查
3. **Swarm Worker 级**（`swarmWorkerHandler`）：classifier 自批 + 转发给 leader
4. **交互级**（`interactiveHandler`）：用户对话框，支持 bridge/channel 远程权限

每个阶段都有 `resolveIfAborted` 防止 stale 决策。此外还有 **speculative classifier** 竞速逻辑：在弹出交互对话框前，先等待 speculative classifier 最多 2 秒，如果高置信度匹配则自动批准。

### 四级权限决策管道

```mermaid
graph LR
    subgraph Stage1[阶段1: 配置级]
        A1[hasPermissionsToUseTool]
        A2[alwaysAlways/alwaysDeny/alwaysAsk]
        A1 --> A2
    end

    subgraph Stage2[阶段2: 协调器级]
        B1[coordinatorHandler]
        B2[后台worker hook]
        B3[classifier检查]
        B1 --> B2
        B2 --> B3
    end

    subgraph Stage3[阶段3: Swarm Worker级]
        C1[swarmWorkerHandler]
        C2[classifier自批]
        C3[转发给leader]
        C1 --> C2
        C2 --> C3
    end

    subgraph Stage4[阶段4: 交互级]
        D1[interactiveHandler]
        D2[用户对话框]
        D3[bridge/channel远程权限]
        D1 --> D2
        D2 --> D3
    end

    Stage1 -->|未匹配| Stage2
    Stage2 -->|未决| Stage3
    Stage3 -->|需用户确认| Stage4

    subgraph Speculative[Speculative Classifier 竞速]
        E1[等待最多2秒]
        E2[高置信度匹配?]
        E3[自动批准]
        E1 --> E2
        E2 -->|是| E3
        E2 -->|否| Stage4
    end

    subgraph Resolve[防Stale决策]
        F1[resolveIfAborted]
    end

    Stage1 -.-> F1
    Stage2 -.-> F1
    Stage3 -.-> F1
    Stage4 -.-> F1

    style Stage1 fill:#c8e6c9
    style Stage2 fill:#a5d6a7
    style Stage3 fill:#81c784
    style Stage4 fill:#66bb6a
    style Speculative fill:#fff9c4
    style Resolve fill:#ffccbc
```

### useVirtualScroll - 最复杂的 Hook（721行）

**量化快照**：`SCROLL_QUANTUM = OVERSCAN_ROWS >> 1 = 40`，将 scrollTop 量化为 40 行 bin，通过 `useSyncExternalStore` 避免每次像素滚动都触发重渲染
**悲观高度策略**：`PESSIMISTIC_HEIGHT = 1`，对未测量项目假设最小高度 1 行，确保不低估导致空白
**滑动窗口限制**：`SLIDE_STEP = 25`，单次 commit 最多新增 25 个项目，防止 194 个项目一次性 mount 导致 ~290ms 同步阻塞
**时间切片**：`useDeferredValue` 让 React 先用旧范围渲染（廉价），再异步切换到新范围（昂贵的 fresh mount），使 62ms 的 mount 阻塞变为可中断
**二分查找优化**：offsets 数组单调递增，用二分查找代替线性扫描，27k 消息时从 O(n) 优化到 O(log n)
**O(viewport) 保障**：`MAX_MOUNTED_ITEMS = 300`，通过位置裁剪确保 fiber 分配始终与视口成比例，10K 会话 PageUp 时从 +270MB 降为可控

### 虚拟滚动优化策略

```mermaid
graph TD
    subgraph Quantization[量化快照]
        Q1[SCROLL_QUANTUM = 40行bin]
        Q2[useSyncExternalStore订阅]
        Q3[避免每次像素滚动触发重渲染]
        Q1 --> Q2
        Q2 --> Q3
    end

    subgraph Pessimistic[悲观高度策略]
        P1[PESSIMISTIC_HEIGHT = 1]
        P2[未测量项目假设最小高度]
        P3[确保不低估导致空白]
        P1 --> P2
        P2 --> P3
    end

    subgraph SlidingWindow[滑动窗口限制]
        S1[SLIDE_STEP = 25]
        S2[单次commit最多新增25个项目]
        S3[防止194个项目一次性mount<br/>导致~290ms同步阻塞]
        S1 --> S2
        S2 --> S3
    end

    subgraph TimeSlicing[时间切片]
        T1[useDeferredValue]
        T2[先用旧范围渲染-廉价]
        T3[异步切换到新范围-昂贵fresh mount]
        T4[62ms mount阻塞变为可中断]
        T1 --> T2
        T2 --> T3
        T3 --> T4
    end

    subgraph BinarySearch[二分查找优化]
        BS1[offsets数组单调递增]
        BS2[二分查找替代线性扫描]
        BS3[27k消息: O(n) → O(log n)]
        BS1 --> BS2
        BS2 --> BS3
    end

    subgraph OViewport[O(viewport)保障]
        O1[MAX_MOUNTED_ITEMS = 300]
        O2[位置裁剪]
        O3[fiber分配与视口成比例]
        O4[10K会话PageUp: +250MB → 可控]
        O1 --> O2
        O2 --> O3
        O3 --> O4
    end

    Quantization --> Performance[渲染性能提升数十倍]
    Pessimistic --> Performance
    SlidingWindow --> Performance
    TimeSlicing --> Performance
    BinarySearch --> Performance
    OViewport --> Performance

    style Quantization fill:#e3f2fd
    style Pessimistic fill:#bbdefb
    style SlidingWindow fill:#90caf9
    style TimeSlicing fill:#64b5f6
    style BinarySearch fill:#42a5f5
    style OViewport fill:#1e88e5
    style Performance fill:#ffeb3b,stroke:#f57f17
```

### useReplBridge - 熔断器模式（722行）

3 次连续 `initReplBridge` 失败后永久停止重试（session 级别），防止每天产生数千次 401 请求。源码注释引用 Datadog 2026-03-08 数据：top stuck client 单日产生 2,879 次 401（占该路由全部 401 的 17%）。

额外设计细节：
- **perpetual session**：assistant 模式下跳过 teardown 的 archive/deregister，利用 bridge-pointer.json 实现 CLI 重启后会话延续
- **inbound message**：claude.ai 发来的消息通过 `enqueue()` 注入 REPL，保留原始 UUID 避免重复
- **权限代理**：构建 `BridgePermissionCallbacks` 让交互级权限处理器可以 race bridge 响应和本地用户操作
- **teardown 排队**：新 init 等待上一次 teardown 完成后再注册，避免 register/deregister 竞争

### ReplBridge 熔断器模式

```mermaid
stateDiagram-v2
    [*] --> Normal: 初始化

    state Normal {
        [*] --> InitReplBridge
        InitReplBridge --> Success: 成功
        InitReplBridge --> Failure: 失败
        Success --> [*]
        Failure --> TrackFailure
        TrackFailure --> CheckCount{连续失败次数?}
        CheckCount --> Reset: < 3次
        CheckCount --> CircuitBreaker: >= 3次
        Reset --> InitReplBridge
    end

    state CircuitBreaker {
        [*] --> PermanentStop
        PermanentStop --> LogData[记录Datadog数据<br/>top stuck client: 2879次/天401]
    end

    Normal --> CircuitBreaker: consecutiveFailures >= 3
    CircuitBreaker --> [*]: Session级别永久停止

    note right of Normal
        replBridgeEnabled翻转
        不重置consecutiveFailuresRef
    end note

    note right of CircuitBreaker
        熔断后无论replBridgeEnabled
        如何变化都不再重试
    end note
```

### ReplBridge 额外架构设计

```mermaid
graph TD
    subgraph PerpetualSession[Perpetual Session]
        PS1[Assistant模式]
        PS2[跳过teardown的archive/deregister]
        PS3[bridge-pointer.json]
        PS4[CLI重启后会话延续]
        PS1 --> PS2
        PS2 --> PS3
        PS3 --> PS4
    end

    subgraph InboundMessage[Inbound Message]
        IM1[claude.ai发来消息]
        IM2[enqueue注入REPL]
        IM3[保留原始UUID]
        IM4[避免重复]
        IM1 --> IM2
        IM2 --> IM3
        IM3 --> IM4
    end

    subgraph PermissionProxy[权限代理]
        PP1[BridgePermissionCallbacks]
        PP2[交互级权限处理器]
        PP3[race bridge响应]
        PP4[本地用户操作]
        PP1 --> PP2
        PP2 --> PP3
        PP2 --> PP4
    end

    subgraph TeardownQueue[Teardown排队]
        TQ1[新init等待上一次teardown完成]
        TQ2[避免register/deregister竞争]
        TQ1 --> TQ2
    end

    style PerpetualSession fill:#e8f5e9
    style InboundMessage fill:#c8e6c9
    style PermissionProxy fill:#a5d6a7
    style TeardownQueue fill:#81c784
```

### useCommandQueue - 极简 Hook

仅 16 行，通过 `useSyncExternalStore` 订阅 `messageQueueManager` 的统一命令队列，返回冻结数组，仅在队列变更时触发重渲染。

---

## 深度分析：什么设计解决了什么问题

### 设计1: 四级权限决策管道

**问题**：权限检查需要在不同场景下有不同的响应速度和交互方式，且 Swarm 架构引入了新的权限代理需求。

**方案**：配置级（最快）→ 协调器级（hooks + classifier）→ Swarm Worker 级（leader 代理）→ 交互级（用户可见）。

**价值**：大部分操作在前两级解决，避免昂贵的用户交互。Swarm Worker 级通过 mailbox 将权限请求转发给 leader，实现了分布式权限决策。

### 设计2: 虚拟滚动的量化快照 + 滑动窗口

**问题**：传统虚拟滚动在终端环境中性能不佳（字符宽度不确定），且大量项目一次性 mount 会导致长时间阻塞。

**方案**：使用 40 行 bin 量化快照（减少 95% 的重渲染）+ SLIDE_STEP=25 滑动窗口（限制单次 mount 成本）+ useDeferredValue 时间切片（使阻塞可中断）。

**价值**：1000 条消息的内存从 ~250MB（250KB/MessageRow）降至可控范围，渲染性能提升数十倍。

### 设计3: ReplBridge 熔断器

**问题**：OAuth 不可恢复时，replBridgeEnabled 被设置同步等路径反复翻转，导致大量无效 401 请求。

**方案**：`consecutiveFailuresRef` 跨 effect 持久化，达到 `MAX_CONSECUTIVE_INIT_FAILURES=3` 后熔断整个 session，无论 replBridgeEnabled 如何变化。

**价值**：从单客户端 2,879 次/天的无效请求降为零。

---

## 相关文档

- [14-前端交互-REPL屏幕系统.md](./14-前端交互-REPL屏幕系统.md)
- [18-前端交互-输入系统.md](./18-前端交互-输入系统.md)
- [10-核心系统-权限系统.md](./10-核心系统-权限系统.md)
