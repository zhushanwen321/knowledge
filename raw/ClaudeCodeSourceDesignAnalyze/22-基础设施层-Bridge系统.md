# 22-基础设施层-Bridge系统

> IDE通信 + 会话管理 + 远程执行 + 认证

---

## 系统概述

Bridge（桥接）系统是 Claude Code 实现 **Remote Control（远程控制）** 功能的核心基础设施。它解决了同一个 Claude Code Agent 在本地 CLI 进程与远程 Web/Mobile 端之间 **双向实时通信** 的根本问题。

Bridge 系统的核心设计目标是：让用户在本地设备上运行的 Claude Code Agent 可以通过 `claude.ai/code` 网页或 Claude 移动 App 进行远程访问和控制。这不只是简单的 WebSocket 转发——它需要处理会话生命周期、进程管理、认证令牌刷新、容量控制、网络恢复等复杂问题。

---

## 系统架构设计

### 整体架构图

```mermaid
graph TB
    subgraph ClaudeAI["Claude.ai Server"]
        subgraph EnvAPI["Environments API (v1)"]
        end
        subgraph SessionMgmt["Session Mgmt (sessions)"]
        end
        subgraph SessionIngress["Session Ingress/CCR (v1/v2)"]
        end

        subgraph WorkQueue["Work Queue (Redis Streams)"]
            WQOps["poll → work dispatch → acknowledge → heartbeat → stop"]
        end

        EnvAPI --> WorkQueue
        SessionMgmt --> WorkQueue
        SessionIngress --> WorkQueue
    end

    subgraph LocalBridge["Local Bridge Process"]
        subgraph BridgeMain["bridgeMain.ts (bridgeMain/bridgeHeadless)"]
            subgraph BridgeLoop["runBridgeLoop (Poll Loop)"]
                BLOps["register → poll → decode work → ack → spawn → done"]
            end
            subgraph CapacityWake["At-Capacity: Heartbeat Loop"]
                HB["heartbeatActiveWorkItems() → capacityWake"]
            end
        end

        subgraph BridgeModules["Bridge Modules"]
            BridgeAPI["bridgeApi (HTTP)"]
            SessionRunner["sessionRunner (spawn child)"]
            ReplBridge["replBridge / remoteBridgeCore<br/>(REPL: v1 env/v2 envless)"]
        end

        subgraph ChildProcess["Child Claude Process"]
            SDK["SDK --print mode"]
        end

        BridgeLoop --> BridgeModules
        SessionRunner --> ChildProcess
    end

    %% 连接关系
    WorkQueue -. "HTTPS (poll/work/stop)" .-> BridgeMain
    SessionIngress -. "WebSocket (session ingress)<br/>or SSE (CCR v2)" .-> ReplBridge

    classDef server fill:#e1f5fe,stroke:#01579b,stroke-width:2px
    classDef local fill:#f3e5f5,stroke:#4a148c,stroke-width:2px
    classDef module fill:#fff3e0,stroke:#e65100,stroke-width:1px

    class ClaudeAI,EnvAPI,SessionMgmt,SessionIngress,WorkQueue server
    class LocalBridge,BridgeMain,BridgeLoop,CapacityWake,ChildProcess local
    class BridgeAPI,SessionRunner,ReplBridge,SDK module
```

### 两种运行模式

1. **Standalone Bridge（独立桥接）** — `claude remote-control` CLI 命令
   - 入口：`bridgeMain.ts` 的 `bridgeMain()` → `runBridgeLoop()`
   - 交互式终端，带 TUI 状态显示
   - 支持 spawn 模式（same-dir/worktree/single-session）

2. **REPL Bridge（REPL 桥接）** — `/remote-control` 命令
   - 入口：`initReplBridge.ts` → `initBridgeCore()` → `replBridge.ts`
   - 通过 React Hook `useReplBridge.tsx` 集成到 REPL 界面
   - 支持 perpetual（持久化）模式用于 Assistant Mode

3. **Headless Bridge（无头桥接）** — `remoteControl` daemon worker
   - 入口：`bridgeMain.ts` 的 `runBridgeHeadless()`
   - 非交互式，由 daemon supervisor 管理生命周期
   - 通过 IPC AuthManager 获取认证令牌

### 两条执行路径

**v1 路径（Environments-based）**：`register → poll → ack → heartbeat → deregister`
- 依赖 Environments API 层（`/v1/environments/bridge`）
- 通过 long-polling 获取工作项（work items）
- 使用 WebSocket 连接到 Session Ingress

**v2 路径（Env-less/CCR-based）**：`POST /bridge → worker_jwt → direct CCR`
- 跳过 Environments API 层，核心逻辑在 `remoteBridgeCore.ts` 的 `initEnvLessBridgeCore()`
- 直接通过 CCR（Code Control Runtime）v2 端点
- 使用 SSE（Server-Sent Events）+ CCRClient 进行通信
- 由 GrowthBook gate `tengu_bridge_repl_v2` 控制
- v2 配置由 `envLessBridgeConfig.ts` 管理（含独立的 `tengu_bridge_repl_v2_config` min_version 门控）

---

## 核心模块详解

### 1. bridgeMain.ts (~2900 行) — 会话生命周期管理

**核心职责**：管理整个 Bridge 的生命周期循环，包括环境注册、工作轮询、会话生成、状态显示和优雅关闭。

**关键函数**：

- `runBridgeLoop()` — 核心轮询循环
  - 注册 Bridge 环境 → 轮询工作项 → 解码 work secret → 确认工作 → 生成子进程 → 等待完成 → 归档会话 → 注销环境
  - 包含指数退避重连机制（连接错误：2s → 120s cap，10min 放弃；通用错误：500ms → 30s cap，10min 放弃）
  - 系统睡眠检测（超过 2x 连接退避 cap 即 240s 时重置错误预算）
  - At-capacity 心跳循环（当会话数达上限时保持活跃）

- `bridgeMain()` — CLI 入口
  - 解析命令行参数（--spawn, --capacity, --session-id, --continue）
  - 首次运行时显示信任对话框
  - 支持 spawn 模式切换（运行时按 'w' 键切换 same-dir/worktree）
  - 崩溃恢复指针（bridge-pointer.json）

- `runBridgeHeadless()` — 无头入口
  - daemon worker 使用
  - 无 TUI，日志输出到管道
  - 抛出 `BridgeHeadlessPermanentError` 用于不可重试的错误

**设计精妙之处**：

```typescript
// 会话崩溃恢复指针 — 每小时刷新一次
// 即使进程被 kill -9，下次启动也能恢复
if (initialSessionId && spawnMode === 'single-session') {
  await writeBridgePointer(config.dir, {
    sessionId: initialSessionId,
    environmentId,
    source: 'standalone',
  })
  pointerRefreshTimer = setInterval(
    writeBridgePointer,
    60 * 60 * 1000,  // 每小时刷新
    config.dir,
    pointerPayload,
  )
  pointerRefreshTimer.unref()  // 不让 interval 阻止进程退出
}
```

### 2. bridgeApi.ts — HTTP 客户端

**核心职责**：封装所有与服务器交互的 HTTP API 调用。

**关键设计**：

- `createBridgeApiClient()` 工厂函数 — 依赖注入模式
  - `onAuth401` 回调：OAuth 令牌刷新（避免导入 ~1300 个模块）
  - `getTrustedDeviceToken` 回调：安全设备认证（CCR v2 的 ELEVATED SecurityTier）

- `withOAuthRetry()` — 401 自动重试
  - 收到 401 → 调用 `onAuth401` 刷新令牌 → 重试一次
  - 无刷新处理器的路径（daemon worker）直接抛出 `BridgeFatalError`

- `BridgeFatalError` — 不可重试的致命错误
  - 401：认证失败
  - 403：权限不足（含 `environment_expired` / `lifetime` 特殊处理）
  - 404：未找到
  - 410：会话已过期
  - 429：轮询过于频繁（可重试的 Error，非 Fatal）

### 3. bridgeConfig.ts — 连接配置

**核心职责**：统一的 Bridge 认证和 URL 解析。

**设计模式**：Override + Fallback 双层结构

```typescript
// Ant 开发环境覆盖
getBridgeTokenOverride()  // CLAUDE_BRIDGE_OAUTH_TOKEN
getBridgeBaseUrlOverride() // CLAUDE_BRIDGE_BASE_URL

// 生产环境回退
getBridgeAccessToken()  // 覆盖 → OAuth 密钥链
getBridgeBaseUrl()      // 覆盖 → OAuth 配置
```

**解决的问题**：消除之前散落在约 12 个文件中的重复代码（inboundAttachments、BriefTool/upload、bridgeMain、initReplBridge、remoteBridgeCore、daemon workers、/rename、/remote-control 等）。

### 4. bridgeMessaging.ts — 消息中继

**核心职责**：处理 WebSocket/SSE 消息的解析、路由、回声去重和控制请求响应。从 `replBridge.ts` 中提取出来，让 env-based（`initBridgeCore`）和 env-less（`initEnvLessBridgeCore`）两条路径共享相同的中继逻辑。

**关键组件**：

- `handleIngressMessage()` — 入站消息处理
  - 解析 NDJSON 消息
  - 区分 `control_response`、`control_request`、`SDKMessage`
  - 通过 `BoundedUUIDSet` 实现回声过滤

- `handleServerControlRequest()` — 服务端控制请求
  - `initialize`：回复会话能力信息
  - `set_model`：切换模型
  - `set_max_thinking_tokens`：设置思考 tokens
  - `set_permission_mode`：权限模式切换（含策略校验）
  - `interrupt`：中断当前操作

- `BoundedUUIDSet` — 环形缓冲区回声去重
  - FIFO 有界集合，容量满时驱逐最旧条目
  - O(1) 查找，O(capacity) 内存
  - v1 路径容量 2000，v2 路径容量由 GrowthBook `uuid_dedup_buffer_size` 配置

### 5. sessionRunner.ts — 进程生成

**核心职责**：生成子 Claude 进程并管理其生命周期。

**架构决策 — 为什么生成进程而不是直接连接**：

1. **进程隔离**：每个远程会话运行在独立的 Claude 进程中，互不干扰
2. **SDK 模式**：子进程以 `--print --sdk-url <url> --input-format stream-json --output-format stream-json` 模式运行
3. **NDJSON 通信**：通过 stdin/stdout 的 NDJSON 流进行双向通信
4. **活动追踪**：解析子进程 stdout 的 NDJSON 消息来提取工具使用活动
5. **令牌热更新**：通过 stdin 发送 `update_environment_variables` 消息来刷新子进程的访问令牌

```typescript
const child = spawn(deps.execPath, args, {
  cwd: dir,
  stdio: ['pipe', 'pipe', 'pipe'],  // stdin, stdout, stderr 全管道化
  env: {
    ...deps.env,
    CLAUDE_CODE_OAUTH_TOKEN: undefined,  // 剥离父进程的 OAuth 令牌
    CLAUDE_CODE_SESSION_ACCESS_TOKEN: opts.accessToken,  // 使用会话级令牌
  },
})
```

**优雅关闭协议**：
1. SIGTERM → 等待（默认 30s grace period）
2. 超时后 SIGKILL 强杀

### 6. jwtUtils.ts — JWT 刷新机制

**核心职责**：主动在 JWT 过期前刷新令牌。

**设计模式**：世代计数器（Generation Counter）+ 级联定时器

```typescript
const generations = new Map<string, number>()

function nextGeneration(sessionId: string): number {
  const gen = (generations.get(sessionId) ?? 0) + 1
  generations.set(sessionId, gen)
  return gen
}

async function doRefresh(sessionId: string, gen: number): Promise<void> {
  // 如果会话被取消或重新调度，generation 已变更 → 跳过
  if (generations.get(sessionId) !== gen) {
    return  // 防止孤立定时器
  }
  // ... 刷新逻辑 ...
  // 调度后续刷新（30 分钟间隔）
  setTimeout(doRefresh, FALLBACK_REFRESH_INTERVAL_MS, sessionId, gen)
}
```

**解决的问题**：
- **JWT 过期问题**（CC-1263）：没有主动刷新，v2 daemon 会话在 ~5 小时后静默死亡
- **竞争条件**：generation 计数器防止过期定时器在 `schedule()` 之后仍然触发
- **失败恢复**：最多重试 3 次，60 秒间隔重试

### 7. workSecret.ts — 认证令牌

**核心职责**：解码 work secret、构建 SDK URL、注册 worker。

**Work Secret 结构**：
```typescript
type WorkSecret = {
  version: number                // 必须为 1
  session_ingress_token: string  // JWT 令牌（sk-ant-si-* 前缀）
  api_base_url: string           // API 基础 URL
  sources: Array<{               // 源信息
    type: string
    git_info?: { type: string; repo: string; ref?: string; token?: string }
  }>
  auth: Array<{ type: string; token: string }>  // 认证信息
  claude_code_args?: Record<string, string> | null  // CLI 参数
  mcp_config?: unknown | null                    // MCP 服务器配置
  environment_variables?: Record<string, string> | null  // 环境变量注入
  use_code_sessions?: boolean    // 服务器驱动的 CCR v2 选择器
}
```

**关键函数**：

- `decodeWorkSecret()` — base64url 解码并验证版本
- `buildSdkUrl()` — 构建 WebSocket SDK URL
  - localhost → `ws://` + `/v2/` 路径
  - 生产 → `wss://` + `/v1/` 路径
- `buildCCRv2SdkUrl()` — 构建 CCR v2 HTTP(S) URL
- `registerWorker()` — 注册 bridge 为 session worker，获取 `worker_epoch`
- `sameSessionId()` — 比较不同标签前缀的会话 ID（`cse_*` vs `session_*`）

### 8. capacityWake.ts — 基于容量的唤醒

**核心职责**：封装 at-capacity 睡眠唤醒原语。

**为什么需要**：当 Bridge 达到最大会话容量时，需要：
1. 睡眠以减少服务器轮询压力
2. 但必须能在以下情况立即唤醒：
   - 有会话完成（容量释放）
   - 外部中止信号（关闭）

```typescript
export function createCapacityWake(outerSignal: AbortSignal): CapacityWake {
  let wakeController = new AbortController()

  return {
    signal(): CapacitySignal {
      // 合并两个信号：outerSignal + wakeController
      const merged = new AbortController()
      outerSignal.addEventListener('abort', abort, { once: true })
      wakeController.signal.addEventListener('abort', abort, { once: true })
      return { signal: merged.signal, cleanup: () => { /* 移除监听器 */ } }
    },
    wake(): void {
      wakeController.abort()     // 唤醒当前睡眠
      wakeController = new AbortController()  // 创建新的控制器供下次使用
    }
  }
}
```

**为什么根据容量来决定是否唤醒**：

- **避免资源浪费**：如果已经满载，持续高频轮询毫无意义
- **快速响应**：一旦有会话完成，需要立即接受新工作
- **心跳保持**：满载期间通过 `heartbeatActiveWorkItems()` 保持活跃会话的租约

### 9. remoteBridgeCore.ts — Env-less 桥接核心（v2 路径）

**核心职责**：v2（Env-less）路径的核心循环。与 `replBridge.ts` 的 `initBridgeCore`（v1，env-based）并列，负责直接通过 CCR v2 端点建立连接，不经过 Environments API 的注册-轮询-确认流程。

**架构意义**：`initBridgeCore`（env-based，~2400 行）和 `initEnvLessBridgeCore`（env-less）是两条完全并列的实现路径，通过 `initReplBridge.ts` 中的 `tengu_bridge_repl_v2` 标志选择。它们共享 `bridgeMessaging.ts` 中的消息中继逻辑。

### 10. bridgeEnabled.ts — Bridge 启用检查

**核心职责**：检查 Remote Control 是否可用，包括编译时 `BRIDGE_MODE` 特性、运行时 `tengu_ccr_bridge` GrowthBook 标志、OAuth 登录状态和组织策略。

**关键函数**：
- `isBridgeAvailable()` — 快速检查（缓存），用于 UI 显示
- `isBridgeAvailable_BLOCKING()` — 阻塞检查，用于启动路径
- `getBridgeUnavailableReason()` / `getBridgeUnavailableReason_BLOCKING()` — 不可用原因诊断
- `isCseShimEnabled()` — 会话 ID 兼容垫片检查
- `isReplBridgeV2Enabled()` — v2 路径检查
- `checkBridgeMinVersion()` / `checkEnvLessMinVersion()` — 版本门控

### 11. trustedDevice.ts — 可信设备令牌

**核心职责**：为 ELEVATED SecurityTier 的 Bridge 会话提供可信设备令牌。当服务端开启 `tengu_sessions_elevated_auth_enforcement` 时，Bridge 必须在 JWT 发放时提供可信设备令牌，通过 `X-Trusted-Device-Token` 请求头发送。

### 12. bridgePointer.ts — 崩溃恢复指针

**核心职责**：管理 `bridge-pointer.json` 文件，用于 Bridge 进程崩溃后的会话恢复。指针文件存储在项目的 `.claude/` 配置目录下，包含 sessionId、environmentId 和 source 信息。`claude remote-control --continue` 通过读取指针文件恢复上次崩溃的会话。

---

## 深度分析：什么设计解决了什么问题

### 1. 为什么需要远程会话？本地执行不够吗？

**本地执行的局限性**：

| 场景 | 本地 CLI | Bridge 远程 |
|------|---------|-------------|
| 离开电脑后继续工作 | 无法操作 | 可通过手机/网页操作 |
| 多设备协作 | 仅限一台设备 | 多设备随时切换 |
| 长时任务监控 | 需要保持终端打开 | 随时查看状态 |
| 异步协作 | 无法分享 | 可分享链接给他人 |

**核心洞察**：Bridge 不是替代本地执行，而是将本地 Agent 的 **能力延伸** 到远程设备。用户仍然在本地运行 Claude Code（有完整的文件系统访问、Git 集成、MCP 工具），但可以通过任何设备与这个 Agent 交互。

### 2. 本地 Agent 和远程 Agent 的区别

**架构上**，它们是同一个 Claude Code 进程：
- 本地 Agent = 直接在终端交互的进程
- 远程 Agent = 通过 Bridge 生成的子进程

**关键区别在于通信通道**：
- 本地：stdin/stdout 直接与用户终端
- 远程：stdin/stdout 通过 Bridge 中继到 WebSocket/SSE

**权限模型完全一致**：远程 Agent 拥有与本地 Agent 相同的工具调用权限、文件系统访问、Git 操作能力。

### 3. 会话生命周期状态机

```mermaid
stateDiagram-v2
    [*] --> 创建: 新会话请求

    创建 --> 运行: 会话启动

    运行 --> 完成: 任务完成
    运行 --> 失败: 执行错误
    运行 --> 中断: 用户断开/关闭

    完成 --> 归档: 不再显示为活跃
    失败 --> 归档: 不再显示为活跃
    中断 --> 归档: 不再显示为活跃

    归档 --> [*]: 会话结束

    运行 --> 归档: 单会话模式 - 退出 Bridge

    完成 --> 空闲: 多会话模式
    失败 --> 空闲: 多会话模式
    空闲 --> 运行: 等待新工作

    note right of 运行
        心跳保持
        活动追踪
        工具调用
    end note

    note right of 归档
        会话历史记录
        可后续查看
    end note
```

**单会话模式**：完成/失败 → 退出 Bridge → 归档会话 → 注销环境
**多会话模式**：完成/失败 → 归档该会话 → 返回空闲 → 等待新工作

### 4. 消息中继机制

```mermaid
sequenceDiagram
    participant User as claude.ai 用户
    participant Server as Claude.ai Server
    participant WQ as Work Queue<br/>(Redis Streams)
    participant Bridge as Bridge Process
    participant Child as Child Claude Process

    User->>Server: 输入消息
    Server->>WQ: 投递到 Work Queue

    loop 轮询循环
        Bridge->>WQ: pollForWork()
        WQ-->>Bridge: 返回 work item
    end

    Bridge->>Bridge: decodeWorkSecret()
    Note over Bridge: 获得 session_ingress_token

    Bridge->>WQ: acknowledgeWork()
    Note over Bridge,WQ: 防止 XAUTOCLAIM 重新投递

    Bridge->>Child: spawn child Claude process<br/>SDK URL + access token

    loop 会话执行
        Child-->>Bridge: stdout NDJSON 消息
        Bridge->>Bridge: extractActivities()
        Note over Bridge: 状态显示更新
    end

    Child-->>Bridge: 会话完成 (done)
    Bridge->>Bridge: onSessionDone()
    Bridge->>Bridge: stopWork + archiveSession

    Bridge-->>Server: 结果回传
    Server-->>User: 显示结果
```

**消息流向（入站）**：
```mermaid
graph LR
    I1["claude.ai"] --> I2["Server"]
    I2 --> I3["Work Queue"]
    I3 --> I4["Bridge pollForWork()"]
    I4 --> I5["Child stdin (NDJSON)"]

    classDef inbound fill:#e8f5e9,stroke:#2e7d32,stroke-width:1px
    class I1,I2,I3,I4,I5 inbound
```

**消息流向（出站）**：
```mermaid
graph LR
    O1["Child stdout (NDJSON)"] --> O2["Bridge 解析"]
    O2 --> O3_V1["v1: POST to Session-Ingress"]
    O2 --> O3_V2["v2: CCR API"]
    O3_V1 --> O4["claude.ai 显示"]
    O3_V2 --> O4

    classDef outbound fill:#fff3e0,stroke:#e65100,stroke-width:1px
    class O1,O2,O3_V1,O3_V2,O4 outbound
```

### 5. 网络断开的恢复机制

**多层次恢复策略**：

```mermaid
graph TB
    subgraph Recovery["网络断开恢复策略"]
        subgraph ConnLayer["连接层"]
            CL1["指数退避 + 抖动"]
            CL2["2s → 4s → 8s → ... → 120s cap"]
            CL1 --> CL2
        end

        subgraph ErrorLayer["通用错误层"]
            EL1["指数退避 + 抖动"]
            EL2["500ms → 1s → 2s → ... → 30s cap"]
            EL1 --> EL2
        end

        subgraph Budget["错误预算"]
            B1["10 分钟连续失败后放弃"]
            B2["连接错误和通用错误各自独立追踪"]
            B1 --> B2
        end

        subgraph Sleep["睡眠检测"]
            S1["间隙 > 240s (2x connCapMs)"]
            S2["重置错误预算"]
            S3["避免笔记本合盖后假死"]
            S1 --> S2 --> S3
        end

        subgraph Heartbeat["心跳层"]
            H1["满载时心跳保活"]
            H2["300s 租约 TTL"]
            H1 --> H2
        end

        subgraph Session["会话层"]
            SS1["reconnectSession 重新排队"]
            SS2["服务器重新分发工作"]
            SS1 --> SS2
        end

        subgraph JWT["JWT 层"]
            J1["主动刷新 (过期前 5 分钟)"]
            J2["避免认证过期"]
            J1 --> J2
        end
    end

    classDef layer fill:#e3f2fd,stroke:#1565c0,stroke-width:2px
    class Recovery,ConnLayer,ErrorLayer,Budget,Sleep,Heartbeat,Session,JWT layer
```

### 6. 连续失败熔断（3 次 401 后停止重试）为什么重要

**问题背景**：Datadog 数据表明，2026-03-08 单个 IP 产生了 2,879 次 401/天（占该路由总 401 的 17%）。原因是 OAuth 令牌过期后，每次重试都会再次 401。

**熔断机制**（`useReplBridge.tsx`）：

```typescript
const MAX_CONSECUTIVE_INIT_FAILURES = 3

if (consecutiveFailuresRef.current >= MAX_CONSECUTIVE_INIT_FAILURES) {
  // 熔断：停止重试，禁用 Bridge
  setAppState(prev => ({
    ...prev,
    replBridgeEnabled: false,
    replBridgeError: 'disabled after repeated failures · restart to retry'
  }))
  return
}
```

**为什么重要**：
1. **避免资源浪费**：每次 401 都触发完整的 initReplBridge 流程（环境注册、会话创建等）
2. **避免服务器压力**：减少对 POST /v1/environments/bridge 的无意义调用
3. **用户体验**：快速失败比无限重试更好——用户看到明确错误而非假死状态
4. **跨进程共享状态**：通过 `initReplBridge.ts` 中的 `bridgeOauthDeadExpiresAt` + `bridgeOauthDeadFailCount` 持久化到全局配置，其他进程启动时检测到同一 OAuth token 已死则直接跳过

### 7. Worktree 模式 — 隔离并发会话

```mermaid
graph TB
    GitRoot["Git Repository Root"]

    GitRoot --> GitDir[".git/"]
    GitRoot --> SrcDir["src/"]
    GitRoot --> Other["..."]
    GitRoot --> Worktrees[".git/worktrees/"]

    Worktrees --> SessionA["bridge-session-abc123/"]
    Worktrees --> SessionB["bridge-session-def456/"]
    Worktrees --> OtherWT["..."]

    SessionA --> SrcA["src/ (独立修改)"]
    SessionB --> SrcB["src/ (独立修改)"]

    classDef root fill:#f5f5f5,stroke:#333,stroke-width:2px
    classDef wt fill:#e8f5e9,stroke:#2e7d32,stroke-width:2px

    class GitRoot root
    class SessionA,SessionB,SrcA,SrcB wt
```

**解决的问题**：多个远程会话同时修改同一个项目文件时，same-dir 模式会导致竞态条件（一个会话的修改被另一个覆盖）。Worktree 模式为每个会话创建独立的 Git worktree，实现文件系统级隔离。

### 8. 本地/远程执行对上层是否透明

**是，但有边界**：

```mermaid
graph TB
    subgraph Transparent["透明的部分"]
        T1["消息格式 (SDKMessage) 一致"]
        T2["权限检查机制一致"]
        T3["工具调用方式一致"]
    end

    subgraph Opaque["不透明的部分"]
        O1["isBridgeSafeCommand: 远程只能执行安全命令"]
        O2["系统初始化 (system/init) 需单独发送<br/>(REPL 不经过 QueryEngine)"]
        O3["远程无法访问本地 JSX 组件<br/>和不安全的本地命令"]
    end

    subgraph ReactLayer["React 层 (useReplBridge.tsx)"]
        R1["handleInboundMessage"]
        R2["resolveAndPrepend(msg, sanitized)"]
        R3["enqueue({ value, mode: 'prompt',<br/>uuid, bridgeOrigin: true })"]
        R4["标记来源为 Bridge"]
    end

    ReactLayer --> Transparent
    Opaque -. "边界" .-> ReactLayer

    classDef trans fill:#e8f5e9,stroke:#2e7d32,stroke-width:2px
    classDef opaque fill:#ffebee,stroke:#c62828,stroke-width:2px
    classDef react fill:#e3f2fd,stroke:#1565c0,stroke-width:2px

    class Transparent,T1,T2,T3 trans
    class Opaque,O1,O2,O3 opaque
    class ReactLayer,R1,R2,R3,R4 react
```

**透明的部分**：
- 消息格式（SDKMessage）一致
- 权限检查机制一致
- 工具调用方式一致

**不透明的部分**：
- 某些命令标记为 `isBridgeSafeCommand`，远程只能执行安全命令
- 系统初始化（system/init）消息需要单独发送，因为 REPL 不经过 QueryEngine
- 远程无法访问本地 JSX 组件和不安全的本地命令

### 9. CCR v2 兼容层 — 会话 ID 转换

**问题**：CCR v2 基础设施使用 `cse_*` 标签的会话 ID，但兼容 API 层返回 `session_*` 标签。

**解决方案**：

1. `sameSessionId()`（workSecret.ts）— 比较函数，提取 ID 的最后一段（UUID 部分）进行比较：

```typescript
export function sameSessionId(a: string, b: string): boolean {
  if (a === b) return true
  const aBody = a.slice(a.lastIndexOf('_') + 1)  // 提取 UUID 部分
  const bBody = b.slice(b.lastIndexOf('_') + 1)
  return aBody.length >= 4 && aBody === bBody
}
```

2. `toCompatSessionId()` / `toInfraSessionId()`（sessionIdCompat.ts）— 双向标签转换：
   - `toCompatSessionId(cse_*)` → `session_*`（给兼容 API 层用）
   - `toInfraSessionId(session_*)` → `cse_*`（给基础设施层用）
   - 通过注入 `isCseShimEnabled` gate 避免在 SDK bundle 中引入 GrowthBook 依赖

---

## 与竞品对比

### 对比维度

| 特性 | Claude Code Bridge | GitHub Copilot | Cursor | Replit Agent |
|------|-------------------|----------------|--------|-------------|
| 远程访问 | ✅ 完整双向控制 | ❌ 仅补全 | ❌ 本地 | ✅ 云端 IDE |
| 会话管理 | 进程级隔离 | N/A | N/A | 容器级 |
| 多会话并发 | ✅ 最多 32 个 | N/A | N/A | ✅ 多项目 |
| 认证机制 | OAuth + JWT + 设备令牌 | GitHub OAuth | GitHub OAuth | Replit Auth |
| 网络恢复 | 指数退避 + 心跳 | N/A | N/A | 内置 |
| 崩溃恢复 | bridge-pointer.json | N/A | N/A | 云端持久化 |
| 文件系统访问 | 本地完整访问 | 编辑器内 | 本地 | 云端容器 |
| Git 集成 | 完整（含 worktree 隔离） | PR/Commit | 完整 | 内置 |

### 设计优势

1. **进程隔离优于容器隔离**：Claude Code Bridge 为每个会话生成独立的 Claude 进程，比容器隔离更轻量、启动更快。

2. **Worktree 模式**：Git worktree 隔离是 Claude Code Bridge 独有的创新，解决了并发会话的文件系统竞态问题，同时保持本地 Git 工具链的完整性。

3. **双路径架构**：v1（Environments-based）和 v2（Env-less/CCR-based）路径并存，通过 GrowthBook 灰度控制，支持渐进式迁移。

4. **崩溃恢复指针**：`bridge-pointer.json` 文件让 Bridge 在 kill -9 后仍能恢复会话，这是生产级可靠性的关键设计。

5. **容量感知的轮询调度**：根据当前负载动态调整轮询频率（空载 → 低频，满载 → 心跳保活 + 定期轮询），避免资源浪费。

### 设计挑战

1. **模块依赖隔离**：Bridge 代码需要大量注入回调（`createSession`、`toSDKMessages`、`onAuth401`）来避免导入整个命令注册树（~1300 个模块），这是架构约束下的妥协。

2. **会话 ID 兼容**：`cse_*` vs `session_*` 标签差异需要额外的转换和比较逻辑，增加了复杂度。`sessionIdCompat.ts` 通过可注入的 gate 避免在 SDK bundle 中引入 GrowthBook 依赖。

3. **OAuth 令牌生命周期**：多层令牌（OAuth → session_ingress_token → JWT）和刷新机制需要精心的状态管理。

4. **双路径维护成本**：v1（env-based `initBridgeCore`）和 v2（env-less `initEnvLessBridgeCore`）是完全并列的实现，共享 `bridgeMessaging.ts` 但各自独立演进。这增加了代码维护成本，但保证了渐进式迁移的安全性。

---

## 相关文档

- **核心文件路径**：
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/bridgeMain.ts` — 桥接主循环（~2900 行）
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/bridgeApi.ts` — HTTP API 客户端
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/bridgeConfig.ts` — 连接配置
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/bridgeMessaging.ts` — 消息中继（从 replBridge 提取，v1/v2 共享）
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/sessionRunner.ts` — 进程生成器
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/jwtUtils.ts` — JWT 刷新调度
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/workSecret.ts` — 认证令牌处理
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/capacityWake.ts` — 容量唤醒原语
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/replBridge.ts` — REPL 桥接核心（env-based v1 路径）
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/remoteBridgeCore.ts` — Env-less 桥接核心（v2 路径）
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/initReplBridge.ts` — REPL 初始化入口
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/createSession.ts` — 会话创建 API
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/types.ts` — 类型定义
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/pollConfig.ts` — 轮询配置（GrowthBook 驱动）
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/bridgeUI.ts` — 终端 UI 渲染
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/bridgeStatusUtil.ts` — 状态工具函数
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/bridgeEnabled.ts` — Bridge 启用/权限检查
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/envLessBridgeConfig.ts` — v2 路径配置（含独立 min_version 门控）
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/trustedDevice.ts` — 可信设备令牌（ELEVATED SecurityTier）
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/sessionIdCompat.ts` — 会话 ID 兼容层（cse_* vs session_*）
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/bridgePointer.ts` — 崩溃恢复指针（bridge-pointer.json）
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/replBridgeTransport.ts` — 传输层抽象（WebSocket/SSE）
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/replBridgeHandle.ts` — REPL Bridge 句柄
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/inboundAttachments.ts` — 入站附件处理
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/inboundMessages.ts` — 入站消息处理
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/bridgePermissionCallbacks.ts` — 权限回调处理
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/flushGate.ts` — 刷新门控
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/codeSessionApi.ts` — CCR v2 会话 API
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/bridgeDebug.ts` — 调试工具（/bridge-kick）
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/debugUtils.ts` — 调试工具函数
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/bridge/pollConfigDefaults.ts` — 轮询配置默认值
  - `/Users/zhushanwen/GitApp/claude-code-source-code/src/hooks/useReplBridge.tsx` — React Hook 集成

- **关键类型定义**（来自 `types.ts`）：
  - `BridgeConfig` — 桥接配置（目录、机器名、分支、Git URL、最大会话数、spawn 模式、bridgeId、workerType、sessionTimeoutMs 等）
  - `WorkSecret` — 工作秘密（完整字段见上方模块 7 详解）
  - `SessionHandle` — 会话句柄（done、kill、forceKill、writeStdin、updateAccessToken、activities、currentActivity）
  - `BridgeLogger` — 日志接口（TUI 和 headless 的不同实现，含多会话显示方法）
  - `SessionSpawner` — 会话生成器接口
  - `SpawnMode` — 'single-session' | 'worktree' | 'same-dir'
  - `BridgeWorkerType` — 'claude_code' | 'claude_code_assistant'

- **关键设计模式**：
  - **依赖注入**：避免模块间的循环依赖和过度导入
  - **工厂模式**：`createBridgeApiClient`、`createSessionSpawner`、`createBridgeLogger`
  - **策略模式**：v1 vs v2 路径、same-dir vs worktree 模式
  - **观察者模式**：`onStateChange`、`onInboundMessage`、`onUserMessage` 回调
  - **熔断器模式**：MAX_CONSECUTIVE_INIT_FAILURES = 3

- **GrowthBook 特性标志**：
  - `BRIDGE_MODE` — 编译时特性开关（`feature('BRIDGE_MODE')`），控制 Bridge 代码是否编译
  - `tengu_ccr_bridge` — 远程模式运行时总开关
  - `tengu_bridge_repl_v2` — 无环境路径（env-less），v2 入口
  - `tengu_bridge_repl_v2_cse_shim_enabled` — 会话 ID 兼容垫片
  - `tengu_ccr_bridge_multi_session` — 多会话生成（注意前缀是 `tengu_ccr_`，不是 `tengu_`）
  - `tengu_bridge_poll_interval_config` — 轮询间隔动态配置
  - `tengu_bridge_system_init` — 系统初始化消息发送（在 `useReplBridge.tsx` 中使用）
  - `ccr_v2_compat_enabled` — 服务端 CCR v2 兼容层（服务端标志，客户端检测其效果）

- **错误处理策略**：
  - `BridgeFatalError` — 不可重试的致命错误（401/403/404/410）
  - 指数退避 + 25% 抖动 — 连接错误（2s~120s）和通用错误（500ms~30s）独立追踪
  - 连续 3 次 init 失败熔断 — 避免无限重试死循环
  - 10 分钟错误预算 — 超过后放弃重连（连接和通用各自独立计时）
  - 系统睡眠检测 — 间隙超过 2x connCapMs（240s）时重置错误预算

- **认证链路**：
```mermaid
sequenceDiagram
    participant User as 用户
    participant OAuth as OAuth Service<br/>(claude.ai)
    participant Bridge as Bridge Process
    participant Server as Claude.ai Server
    participant Child as Child Process
    participant JWT as JWT Manager

    User->>OAuth: 登录
    OAuth-->>Bridge: OAuth Token

    Bridge->>Server: Bridge 注册
    Server-->>Bridge: Environment Secret<br/>(base64url JSON)

    Bridge->>Bridge: decodeWorkSecret()
    Note over Bridge: 获得 Session Ingress Token<br/>(JWT, sk-ant-si-*)

    Bridge->>Child: spawn 子进程
    Note over Child: CLAUDE_CODE_SESSION_ACCESS_TOKEN

    loop JWT 刷新
        JWT->>Server: 刷新请求
        Note over JWT: 5 分钟提前刷新<br/>30 分钟 fallback
        Server-->>JWT: 新 JWT
    end
```

---
