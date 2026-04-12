---
title: "22-基础设施层-Bridge系统"
type: source
created: 2026-04-11
tags: [Claude Code, Bridge 架构, 基础设施, AI Agent]
confidence: high
source_file: "/Users/zhushanwen/GitApp/claude-code-source-code/raw/ClaudeCodeSourceDesignAnalyze/22-基础设施层-Bridge系统.md"
---

# 22-基础设施层-Bridge系统

> IDE通信 + 会话管理 + 远程执行 + 认证

---

## 结构化摘要

Bridge 系统是 Claude Code 实现 **Remote Control（远程控制）** 功能的核心基础设施，解决同一个 Agent 在本地 CLI 进程与远程 Web/Mobile 端之间 **双向实时通信** 的根本问题，让用户可通过 `claude.ai/code` 网页或 Claude 移动 App 远程访问和控制本地运行的 Claude Code Agent。

### 核心架构

```text
Claude.ai Server (Environments API + Work Queue Redis Streams + Session Ingress/CCR)
         │                                    │
         │  HTTPS (poll/work/stop)            │  WebSocket (v1) / SSE (v2 CCR)
┌────────▼────────────────────────────────────▼─────────────────────────────┐
│                        Local Bridge Process                               │
│  bridgeMain.ts (runBridgeLoop) ──→ bridgeApi.ts ──→ sessionRunner.ts      │
│  ├── register → poll → ack → spawn child → wait → archive → deregister    │
│  ├── at-capacity heartbeat loop                                           │
│  └── exponential backoff + jitter (conn: 2s→120s, general: 500ms→30s)    │
│                                                                           │
│  三种模式: Stand Bridge(remote-control) / REPL Bridge(/remote-control)    │
│            / Headless Bridge(daemon worker)                               │
│  两条路径: v1 Environments-based / v2 Env-less CCR-based                  │
└───────────────────────────────────────────────────────────────────────────┘
```

### 十二个核心模块

1. **bridgeMain.ts (~2900 行)** — 会话生命周期管理：核心轮询循环（注册 → 轮询 → 解码 work secret → 确认 → 生成子进程 → 等待 → 归档 → 注销），指数退避重连（连接 2s→120s cap，通用 500ms→30s cap），10 分钟错误预算，系统睡眠检测（>240s 重置预算），at-capacity 心跳循环，崩溃恢复指针（bridge-pointer.json 每小时刷新）。

2. **bridgeApi.ts** — HTTP 客户端：`createBridgeApiClient()` 工厂（依赖注入 onAuth401/getTrustedDeviceToken 回调，避免导入 ~1300 个模块），`withOAuthRetry()` 401 自动重试，`BridgeFatalError` 不可重试错误分类（401/403/404/410）。

3. **bridgeConfig.ts** — 连接配置：Override + Fallback 双层结构（Ant 开发环境覆盖 → 生产 OAuth 密钥链回退），消除散落在 ~12 个文件中的重复代码。

4. **bridgeMessaging.ts** — 消息中继：从 replBridge 提取，v1/v2 共享；`handleIngressMessage()` 解析 NDJSON、回声过滤（BoundedUUIDSet），`handleServerControlRequest()` 处理 initialize/set_model/set_max_thinking_tokens/set_permission_mode/interrupt。

5. **sessionRunner.ts** — 进程生成：spawn 子 Claude 进程（`--print --sdk-url` 模式），NDJSON stdin/stdout 双向通信，活动追踪（解析 stdout 提取工具使用），令牌热更新（update_environment_variables 消息），优雅关闭（SIGTERM → 30s grace → SIGKILL）。

6. **jwtUtils.ts** — JWT 刷新：世代计数器 + 级联定时器模式，过期前 5 分钟主动刷新，30 分钟 fallback 间隔，最多 3 次重试 60 秒间隔，解决 CC-1263（v2 daemon 5 小时后静默死亡）。

7. **workSecret.ts** — 认证令牌：base64url 解码验证，buildSdkUrl（localhost ws:// 生产 wss://），registerWorker 获取 worker_epoch，sameSessionId 比较（cse_* vs session_* 提取 UUID 部分）。

8. **capacityWake.ts** — 容量唤醒：AbortController 信号合并（outerSignal + wakeController），满载时睡眠降轮询压力，会话完成/中止信号立即唤醒。

9. **remoteBridgeCore.ts** — v2 路径核心：`initEnvLessBridgeCore()` 直接通过 CCR v2 端点，不经过 Environments API 注册-轮询流程，SSE + CCRClient 通信。

10. **bridgeEnabled.ts** — 启用检查：编译时 `BRIDGE_MODE` + 运行时 `tengu_ccr_bridge` + OAuth 登录 + 组织策略，`isBridgeAvailable()` 缓存检查 vs `isBridgeAvailable_BLOCKING()` 阻塞检查。

11. **trustedDevice.ts** — 可信设备令牌：ELEVATED SecurityTier 认证，`X-Trusted-Device-Token` 请求头，服务端 `tengu_sessions_elevated_auth_enforcement` 门控。

12. **bridgePointer.ts** — 崩溃恢复：管理 `bridge-pointer.json`（sessionId + environmentId + source），`claude remote-control --continue` 恢复上次崩溃会话。

### 九项深度设计分析

| 设计 | 解决问题 | 关键机制 |
|------|---------|---------|
| 远程会话必要性 | 本地 Agent 能力延伸到远程设备 | 不是替代而是延伸，权限模型完全一致 |
| 双路径架构 | 渐进式迁移安全 | v1 env-based + v2 env-less CCR，GrowthBook 灰度 |
| 会话生命周期状态机 | 清晰的状态转换 | 创建 → 运行 → 完成/失败/中断/归档 |
| 消息中继双向流 | NDJSON 统一格式 | 入站: Server → Bridge poll → Child stdin; 出站: Child stdout → API → claude.ai |
| 五层网络恢复 | 从瞬断到长时离线全覆盖 | 指数退避 → 错误预算 → 睡眠检测 → 心跳保活 → 重连排队 |
| 3 次 401 熔断 | 单日 2,879 次无意义重试 → 零 | 跨进程共享 dead token 状态，快速失败优于假死 |
| Git worktree 隔离 | 并发会话文件系统竞态 | 每个会话独立 worktree，保持本地 Git 工具链 |
| 本地/远程透明度 | 上层无需关心来源 | SDKMessage 格式一致，bridgeOrigin 标记，安全命令白名单 |
| CCR v2 会话 ID 兼容 | cse_* vs session_* 标签差异 | sameSessionId 提取 UUID 比较，toCompat/toInfra 双向转换 |

### 竞品对比亮点

| 维度 | Claude Code Bridge | GitHub Copilot | Cursor | Replit Agent |
|------|-------------------|----------------|--------|-------------|
| 远程访问 | 完整双向控制 | 仅补全 | 本地 | 云端 IDE |
| 多会话并发 | 最多 32 个 | N/A | N/A | 多项目 |
| 认证机制 | OAuth + JWT + 设备令牌 | GitHub OAuth | GitHub OAuth | Replit Auth |
| 网络恢复 | 五层指数退避 + 心跳 | N/A | N/A | 内置 |
| 崩溃恢复 | bridge-pointer.json | N/A | N/A | 云端持久化 |
| Git 隔离 | Worktree 模式 | N/A | N/A | 云端容器 |
| 进程隔离 | 每会话独立进程 | N/A | N/A | 容器级 |

### 关键设计决策

| 决策 | 解决问题 | 权衡 |
|------|---------|------|
| 生成子进程而非直连 | 进程隔离 + SDK 模式 + NDJSON 通信 | 额外进程开销 |
| 依赖注入回调 | 避免导入 ~1300 个模块的循环依赖 | 代码传递复杂 |
| 双路径并存 | 渐进式迁移安全性 | 维护成本翻倍 |
| 容量感知轮询 | 满载时降频节省资源 | 实现复杂度 |
| bridge-pointer.json | kill -9 后仍能恢复 | 文件系统 I/O |

### 认证链路

```text
用户登录 → OAuth Token (claude.ai)
  → Bridge 注册 → Environment Secret (base64url JSON)
    → Work Secret → Session Ingress Token (JWT, sk-ant-si-*)
      → Child Process → CLAUDE_CODE_SESSION_ACCESS_TOKEN
        → JWT 刷新 → 5 分钟提前 / 30 分钟 fallback
```

### GrowthBook 特性标志

- `BRIDGE_MODE` — 编译时开关
- `tengu_ccr_bridge` — 远程模式运行时总开关
- `tengu_bridge_repl_v2` — v2 无环境路径入口
- `tengu_bridge_repl_v2_cse_shim_enabled` — 会话 ID 兼容垫片
- `tengu_ccr_bridge_multi_session` — 多会话生成
- `tengu_bridge_poll_interval_config` — 轮询间隔动态配置
- `tengu_bridge_system_init` — 系统初始化消息

---

## 相关文件

- `src/bridge/bridgeMain.ts` — 桥接主循环（~2900 行）
- `src/bridge/bridgeApi.ts` — HTTP API 客户端
- `src/bridge/bridgeConfig.ts` — 连接配置
- `src/bridge/bridgeMessaging.ts` — 消息中继（v1/v2 共享）
- `src/bridge/sessionRunner.ts` — 进程生成器
- `src/bridge/jwtUtils.ts` — JWT 刷新调度
- `src/bridge/workSecret.ts` — 认证令牌处理
- `src/bridge/capacityWake.ts` — 容量唤醒原语
- `src/bridge/replBridge.ts` — REPL 桥接核心（v1 路径）
- `src/bridge/remoteBridgeCore.ts` — Env-less 桥接核心（v2 路径）
- `src/bridge/initReplBridge.ts` — REPL 初始化入口
- `src/bridge/bridgeEnabled.ts` — Bridge 启用/权限检查
- `src/bridge/bridgePointer.ts` — 崩溃恢复指针
- `src/bridge/trustedDevice.ts` — 可信设备令牌
- `src/bridge/sessionIdCompat.ts` — 会话 ID 兼容层
- `src/bridge/envLessBridgeConfig.ts` — v2 路径配置
- `src/bridge/types.ts` — 类型定义
- `src/hooks/useReplBridge.tsx` — React Hook 集成

---

## 双链

- 关联核心系统：[[03-核心系统-Agent循环系统]]、[[12-核心系统-命令系统]]、[[08-核心系统-技能系统]]
- 关联前端交互：[[16-前端交互-ReactHooks系统]]（useReplBridge Hook）
- 关联基础设施：[[21-基础设施层-API服务]]、[[23-基础设施层-消息系统]]
- 关联概念：[[多层错误恢复]]、[[权限控制]]、[[Agent 系统]]
- 上级文档：[[Claude Code 源代码深度分析]]
