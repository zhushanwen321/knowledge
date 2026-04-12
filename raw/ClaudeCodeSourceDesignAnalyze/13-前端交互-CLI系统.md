# 13-前端交互-CLI系统

> CLI入口 + 打印系统(5594行) + 传输层 + 自研Ink渲染引擎(96文件)

---

## 系统概述

CLI 系统是用户与 Agent 交互的入口，负责：启动路由、交互式 TUI、Headless/SDK 模式、传输层抽象。

**传输层继承体系**: `StructuredIO` (stdio NDJSON 传输) ← `RemoteIO` (WebSocket/SSE 传输，用于 SDK 模式)

**关键数据**：
| 文件 | 行数 | 职责 |
|------|------|------|
| `src/cli/print.ts` | 5,594 行 | Headless/SDK 模式执行引擎 |
| `src/entrypoints/cli.tsx` | 302 行 | CLI 入口与快速路径路由 |
| `src/main.tsx` | 4,683 行 | 交互式模式主入口 |
| `src/ink/` 目录 | 96 文件 (TS/TSX) | 自研 Ink 渲染引擎 |
| `src/cli/structuredIO.ts` | 859 行 | 结构化 stdio 传输抽象 |

---

## 系统架构设计

```mermaid
graph TD
    A[用户输入 claude] --> B{参数解析}
    B -->|--version/-v| C[快速路径: 直接打印版本号<br/>零导入加载]
    B -->|-p prompt| D[Headless/Print 模式<br/>NDJSON 流]
    B -->|prompt| E[交互式 TUI 模式<br/>Ink + React]
    B -->|daemon| F[Daemon 模式<br/>长运行 supervisor]
    B -->|bridge/rc/remote/sync| G[Bridge 模式<br/>远程控制]
    B -->|ps/logs/attach/kill| H[后台会话管理]
    B -->|new/list/reply| I[Template Job 命令]
    B -->|environment-runner| J[BYOC 环境 Runner]
    B -->|self-hosted-runner| K[自托管 Runner]
    B -->|--tmux --worktree| L[Worktree + tmux 快速路径]
    B -->|其他参数| M[加载完整 CLI<br/>main.tsx]

    classDef fastPath fill:#90EE90,stroke:#2E8B57
    classDef headless fill:#FFD700,stroke:#DAA520
    classDef tui fill:#87CEEB,stroke:#4682B4
    classDef other fill:#F0F0F0,stroke:#999

    class C fastPath
    class D headless
    class E tui
    class F,G,H,I,J,K,L,M other
```

### 三种传输模式对比

| 维度 | Interactive (TUI) | Headless/Print (-p) | Remote (SDK) |
|------|-------------------|---------------------|--------------|
| 输出格式 | 全屏 React 组件 | NDJSON 流 | NDJSON + CCR v2 事件 |
| 传输层 | 直接终端 I/O | StructuredIO (stdio) | RemoteIO (WebSocket/SSE/Hybrid) |
| 权限处理 | 内联对话框 | can_use_tool 控制请求 | 桥接给 IDE 弹窗 |
| 典型场景 | 开发者日常使用 | CI/CD, 脚本, 评估 | VS Code 扩展, CCR |

### 三种传输模式架构对比

```mermaid
graph LR
    subgraph Interactive_TUI["Interactive TUI 模式"]
        A1[用户输入] --> A2[Ink 渲染引擎]
        A2 --> A3[React 组件树]
        A3 --> A4[全屏终端输出]
        A5[权限请求] --> A6[内联对话框]
    end

    subgraph Headless_Print["Headless/Print -p 模式"]
        B1[用户输入] --> B2[print.ts 执行引擎]
        B2 --> B3[StructuredIO]
        B3 --> B4[NDJSON stdout 流]
        B5[权限请求] --> B6[can_use_tool 控制协议]
    end

    subgraph Remote_SDK["Remote SDK 模式"]
        C1[IDE 输入] --> C2[RemoteIO]
        C2 --> C3[WebSocket/SSE]
        C3 --> C4[CCR v2 事件流]
        C5[权限请求] --> C6[桥接 IDE 弹窗]
    end

    classDef tui fill:#87CEEB,stroke:#4682B4
    classDef headless fill:#FFD700,stroke:#DAA520
    classDef remote fill:#DDA0DD,stroke:#9370DB

    class Interactive_TUI tui
    class Headless_Print headless
    class Remote_SDK remote
```

---

## 深度分析：什么设计解决了什么问题

### 设计1: print.ts 为何 5,594 行不分拆?

**问题**: Headless 模式需要完整执行引擎处理消息循环、MCP 管理、控制协议、权限系统。

**方案**: 将所有 headless 逻辑集中在一个文件中。外层 `runHeadless()` 负责初始化（MCP 连接、工具组装、会话恢复），内层 `runHeadlessStreaming()` 是核心 async generator，返回 `AsyncIterable<StdoutMessage>`。

**为什么不拆分的精妙之处**：
1. **单一闭包状态**: `runHeadlessStreaming()` 维护 40+ 个闭包变量，拆分意味着传递巨大上下文对象
2. **控制流连续性**: do-while 循环需 await 权限请求、MCP 连接等，拆分后调试极其困难
3. **Feature flag 门控**: 使用 `feature('FLAG')` 函数 + 条件 `require()` 实现编译时 DCE，单文件让 feature gate 更集中高效
4. **热路径优化**: 减少模块间函数调用链意味着更少 V8/Wasm 调用开销

**代价**: 文件难以导航，新人上手成本高。但对"一旦部署就很少改动"的组件，运行时性能比可读性重要。

### 设计2: 快速路径架构

```typescript
// cli.tsx: --version 快速路径,零模块加载
if (args.length === 1 && (args[0] === '--version' || args[0] === '-v' || args[0] === '-V')) {
  console.log(`${MACRO.VERSION} (Claude Code)`)
  return  // 不加载任何其他模块
}
```

所有快速路径使用动态 `import()` 而非静态 `import`，确保未触发路径的代码完全不被加载。

### 设计3: 命令批合并优化

**问题**: Headless 模式下多个 prompt 快速到达，每个都触发 ask() 会导致 N 次独立 API 调用。

**方案**: `canBatchWith()` 判断是否可合并：
```typescript
return next.mode === 'prompt' && next.workload === head.workload && next.isMeta === head.isMeta
```

- `workload` 匹配: 确保计费归属正确
- `isMeta` 匹配: 系统 tick 不合并到用户 prompt

**Headless 模式核心执行流程**:

```mermaid
sequenceDiagram
    participant User as 用户/SDK
    participant CLI as CLI 入口
    participant Print as print.ts<br/>执行引擎
    participant MCP as MCP Server
    participant LLM as LLM API
    participant SIO as StructuredIO

    User->>CLI: claude -p "prompt"
    CLI->>Print: runHeadless()
    Print->>MCP: 初始化连接
    Print->>Print: 组装工具列表
    Print->>Print: 恢复会话状态 (如有)

    loop 消息循环 runHeadlessStreaming()
        Print->>LLM: 发送 prompt + 工具上下文
        LLM-->>Print: 流式响应

        alt 工具调用
            Print->>MCP: can_use_tool 请求
            MCP-->>Print: 权限响应
            Print->>SIO: 发送控制请求
            SIO-->>User: 用户授权对话框
            User-->>SIO: 授权响应
            SIO-->>Print: control_response
        end

        Print->>SIO: stdoutMessage (FIFO 队列)
        SIO-->>User: NDJSON 事件流

        alt 命令批合并
            Print->>Print: canBatchWith() 判断
            Note over Print: mode/workload/isMeta 匹配
            Print->>LLM: 合并多个 prompt
        end
    end

    Print-->>User: 完成/错误
```

### 设计4: StructuredIO 双向控制协议

**问题**: SDK 模式下，IDE 需要：(1) 接收 Agent 的流式输出，(2) 请求用户授权（工具权限、沙箱网络访问等）。

**方案**: `StructuredIO` 实现了完整的双向 NDJSON 协议：
- **出站** (`outbound: Stream<StdoutMessage>`): SDK 事件（assistant 消息、结果、状态变更等）通过 FIFO 队列发送到 stdout
- **入站** (`structuredInput: AsyncGenerator`): 从 stdin 读取 SDK 消息（用户输入、control_response）
- **控制请求**: `can_use_tool` 类型让 SDK 宿主弹出权限对话框，`SandboxNetworkAccess` 是沙箱网络权限的合成工具名
- **防乱序**: `outbound` 队列确保控制请求不会越过流式事件的顺序

`RemoteIO` 继承 `StructuredIO`，将 stdio 替换为 WebSocket/SSE 传输，支持远程 IDE 连接。

**传输层继承体系**:

```mermaid
classDiagram
    class StructuredIO {
        +Stream~StdoutMessage~ outbound
        +AsyncGenerator structuredInput
        +FIFO 队列
        +can_use_tool 控制请求
        +SandboxNetworkAccess 权限
    }

    class RemoteIO {
        +WebSocket 连接
        +SSE 流
        +Hybrid 模式<br/>WS读+POST写
        +CCR v2 事件
    }

    StructuredIO <|-- RemoteIO : 继承

    note for StructuredIO "stdio NDJSON 传输<br/>双向控制协议"
    note for RemoteIO "WebSocket/SSE 传输<br/>SDK 远程模式"
```

### 设计5: 自研 Ink 渲染引擎

Claude Code 没有使用现成的 Ink 库，而是自研了完整的 React 终端 UI 框架：

**三级色彩抽象**：
1. Termio 层: 原始 ANSI 解析 (termio/parser.ts, termio/sgr.ts 等)
2. Ink Styles 层: 结构化样式类型 (styles.ts)
3. Colorize 层: chalk 集成 + 终端适配 (colorize.ts)

**精妙之处**：
- VS Code 提升: `TERM_PROGRAM=vscode` 且 chalk.level===2 时，强制提升到 level 3 (truecolor)，因为 chalk 的 supports-color 不识别 vscode 的 TERM_PROGRAM，会错误降级到 256-color
- tmux 降级: tmux 下若 chalk.level > 2 则强制降级到 level 2 (256-color)（除非配置了 `CLAUDE_CODE_TMUX_TRUECOLOR`）
- 顺序敏感: boost 先于 clamp 执行，确保 tmux 内嵌在 VS Code 终端时 tmux 的限制优先
- Yoga 布局: 纯 TypeScript 移植的 Flexbox 引擎（非 C++/WASM），覆盖 Ink 实际使用的子集（flex-direction、grow/shrink/basis、align、justify、gap、absolute 定位等）

**双缓冲渲染**：
- `frontFrame` (当前显示) / `backFrame` (正在渲染)
- Diff 算法只发送变更部分到终端

**Ink 渲染引擎架构**:

```mermaid
graph TB
    subgraph Ink渲染引擎["自研 Ink 渲染引擎 (96 文件)"]
        subgraph 色彩抽象["三级色彩抽象"]
            C1[Termio 层<br/>termio/parser.ts<br/>termio/sgr.ts] --> C2[Ink Styles 层<br/>styles.ts]
            C2 --> C3[Colorize 层<br/>colorize.ts + chalk]
        end

        subgraph 布局引擎["Yoga 布局引擎"]
            L1[Flexbox TS 实现<br/>非 C++/WASM]
            L2[flex-direction<br/>grow/shrink/basis]
            L3[align/justify/gap]
            L4[absolute 定位]
            L1 --> L2 & L3 & L4
        end

        subgraph 双缓冲["双缓冲渲染"]
            D1[frontFrame<br/>当前显示] <-->|原子切换| D2[backFrame<br/>正在渲染]
            D2 --> D3[Diff 算法<br/>只发送变更]
        end

        subgraph Screen缓冲["Screen 缓冲"]
            S1[packed cell 缓冲<br/>2 个 Int32/单元格] --> S2[CharPool]
            S1 --> S3[StylePool<br/>位编码技巧]
            S1 --> S4[HyperlinkPool]
        end
    end

    色彩抽象 --> 布局引擎
    布局引擎 --> 双缓冲
    双缓冲 --> Screen缓冲

    classDef layer1 fill:#FFB6C1,stroke:#DB7093
    classDef layer2 fill:#98FB98,stroke:#3CB371
    classDef layer3 fill:#DDA0DD,stroke:#9370DB
    classDef layer4 fill:#F0E68C,stroke:#DAA520

    class 色彩抽象 layer1
    class 布局引擎 layer2
    class 双缓冲 layer3
    class Screen缓冲 layer4
```

**色彩适配策略**:

```mermaid
flowchart TD
    Start[检测终端环境] --> CheckVSCode{TERM_PROGRAM<br/>== vscode?}

    CheckVSCode -->|是| CheckChalk{chalk.level<br/>== 2?}
    CheckVSCode -->|否| CheckTmux{tmux 环境?}

    CheckChalk -->|是| Boost[强制提升到 level 3<br/>truecolor 24-bit]
    CheckChalk -->|否| Keep[保持原 level]

    Boost --> CheckTmux
    Keep --> CheckTmux

    CheckTmux -->|是| CheckConfig{CLAUDE_CODE_TMUX_TRUECOLOR<br/>已配置?}
    CheckTmux -->|否| Render[渲染输出]

    CheckConfig -->|是| Render
    CheckConfig -->|否| Clamp[强制降级到 level 2<br/>256-color]

    Clamp --> Order{执行顺序检查}
    Order -->|boost 先于 clamp| Render
    Order -->|正确| Render

    classDef decision fill:#FFE4B5,stroke:#DAA520
    classDef action fill:#90EE90,stroke:#2E8B57
    classDef start fill:#FFB6C1,stroke:#DB7093

    class Start start
    class CheckVSCode,CheckChalk,CheckTmux,CheckConfig,Order decision
    class Boost,Keep,Clamp,Render action
```

### 设计6: Screen 缓冲 + 差异更新

**三层优化**：
1. 双缓冲: frontFrame / backFrame 原子切换
2. Screen packed cell 缓冲: 每个单元格用 2 个 Int32 编码（`[charId, packed(styleId|hyperlinkId|width)]`），通过 CharPool / HyperlinkPool / StylePool 共享驻留
3. 差异更新: 只发送变更的单元格

**StylePool 的位编码技巧**：
```typescript
// StylePool.intern(): bit 0 编码"样式在空格上是否有可见效果"
// (背景色、反色、下划线、删除线等); 前景样式得到偶数 ID，空间可见样式得到奇数 ID
id = (rawId << 1) | (hasVisibleSpaceEffect(styles) ? 1 : 0)

// 渲染时通过 visibleCellAtIndex() 跳过不可见的空格:
// 对空格单元格用 0x3fffc 位掩码检查是否有 hyperlink 或空间可见样式
// 纯前景样式的空格若与上一渲染样式相同则跳过（cursor-forward 等价）
if (charId === 0 && (word1 & 0x3fffc) === 0) { /* 真正不可见 */ }
```

**StylePool 位编码示意图**:

```mermaid
graph LR
    subgraph Cell["单元格结构 packed cell"]
        A[Int32 word1: charId]
        B[Int32 word2: packed]
    end

    subgraph Packed["word2 位编码"]
        C[bit 0: 可见效果标志] --> D["0=前景样式<br/>1=空间可见样式"]
        C2[bits 1-31: styleId/hyperlinkId/width]
    end

    subgraph Pool["StylePool.intern 流程"]
        E[原始样式] --> F[hasVisibleSpaceEffect?]
        F -->|是| G["rawId << 1 | 1"]
        F -->|否| H["rawId << 1 | 0"]
        G --> I[奇数 ID]
        H --> J[偶数 ID]
    end

    subgraph Render["渲染时检查"]
        K[空格单元格] --> L{charId == 0 &&<br/>word1 & 0x3fffc == 0?}
        L -->|是| M[跳过渲染<br/>cursor-forward]
        L -->|否| N[正常渲染]
    end

    A & B --> C & C2
    D --> K
    I & J --> L

    classDef struct fill:#E6E6FA,stroke:#9370DB
    classDef logic fill:#FFD700,stroke:#DAA520
    classDef result fill:#90EE90,stroke:#2E8B57

    class A,B,C,C2 struct
    class D,F,K,L logic
    class G,H,I,J,M,N result
```

---

## 与竞品对比

| 维度 | Aider | Open Interpreter | Claude Code |
|------|-------|-----------------|-------------|
| 交互模式 | 纯文本 REPL | 纯文本 REPL | 全屏 TUI (Ink) + Headless NDJSON |
| ANSI 渲染 | 依赖终端原生 | 依赖终端原生 | 自研 ANSI 解析器 → React 组件 |
| 布局系统 | 无 | 无 | Yoga (Flexbox) 布局引擎 |
| API 模式 | 无 | 无 | 完整 SDK 控制协议 (20+ 种控制请求) |
| 多传输 | 仅 stdio | 仅 stdio | stdio / WebSocket / SSE / Hybrid (WS读+POST写) |
| 色彩适配 | 无 | 无 | VS Code truecolor 提升 + tmux 降级 |
| 文件规模 | ~10K 行 (Python) | ~8K 行 (Python) | ~65K 行 (TypeScript, 含 Ink 框架) |

### 竞品功能对比矩阵

```mermaid
quadrantChart
    title "CLI Agent 工具功能对比矩阵"
    x-axis "功能少" --> "功能多"
    y-axis "简单" --> "复杂/强大"
    quadrant-1 "功能丰富"
    quadrant-2 "轻量简单"
    quadrant-3 "基础简陋"
    quadrant-4 "功能单一"
    "Aider": [0.3, 0.2]
    "Open Interpreter": [0.35, 0.25]
    "Claude Code": [0.9, 0.85]
```

---

## 相关文档

- [14-前端交互-REPL屏幕系统.md](./14-前端交互-REPL屏幕系统.md)
- [15-前端交互-ReactUI组件系统.md](./15-前端交互-ReactUI组件系统.md)
- [17-前端交互-Ink渲染引擎.md](./17-前端交互-Ink渲染引擎.md)
- [21-基础设施层-API服务.md](./21-基础设施层-API服务.md)
