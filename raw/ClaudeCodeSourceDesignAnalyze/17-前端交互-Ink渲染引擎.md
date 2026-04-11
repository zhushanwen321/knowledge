# 17-前端交互-Ink渲染引擎.md

> react-reconciler + TypeScript Yoga + 双缓冲屏幕 + 共享池

---

## 系统概述

Claude Code 没有使用现成的 Ink 库，而是自研了一套完整的 React 终端 UI 框架，包含 96 个 TypeScript 文件，覆盖渲染器、布局引擎、屏幕缓冲、事件系统、组件库等。

**核心组件**：
- react-reconciler 自定义渲染器（`src/ink/reconciler.ts`）
- 纯 TypeScript Yoga 布局引擎（非 WASM，`src/native-ts/yoga-layout/`）
- 双缓冲屏幕（frontFrame/backFrame 交替）
- 共享池（CharPool / StylePool / HyperlinkPool）
- Diff 优化器（`src/ink/optimizer.ts`）

---

## 系统架构设计

```mermaid
graph TD
    A[React Tree] --> B[react-reconciler 自定义渲染器]
    B --> C[TypeScript Yoga 布局引擎]
    C --> D[Output 操作队列]
    D --> E[Screen 双缓冲]
    E --> F[Diff 优化器]
    F --> G[终端写入 ANSI]

    subgraph "渲染器层"
        B
        B1[createInstance]
        B2[commitUpdate]
        B3[resetAfterCommit]
    end

    subgraph "布局层"
        C
        C1[Yoga Flexbox]
        C2[LayoutNode 接口]
    end

    subgraph "屏幕层"
        E
        E1[frontFrame 当前帧]
        E2[backFrame 缓冲帧]
    end

    subgraph "优化层"
        F
        F1[merge cursorMove]
        F2[去重 hyperlink]
        F3[消解 hide/show]
    end
```

**渲染管线**：

```mermaid
sequenceDiagram
    participant React
    participant Reconciler
    participant Yoga
    participant Renderer
    participant Diff
    participant Optimizer
    participant Terminal

    React->>Reconciler: React 组件树更新
    Reconciler->>Reconciler: queueMicrotask 延迟
    Note over Reconciler: throttle 16ms

    Reconciler->>Yoga: onComputeLayout()
    Yoga->>Yoga: calculateLayout()
    Yoga-->>Reconciler: 布局结果

    Reconciler->>Renderer: onRender()
    Renderer->>Renderer: renderer(frontFrame, backFrame)
    Renderer->>Renderer: selection/search overlay 写入

    Renderer->>Diff: LogUpdate.render()
    Diff->>Diff: diffEach(prev.screen, next.screen)
    Diff-->>Optimizer: Diff[]

    Optimizer->>Optimizer: 合并/去重/消解
    Optimizer->>Terminal: writeDiffToTerminal
    Terminal->>Terminal: ANSI 序列 → stdout

    Terminal-->>Renderer: swap frames
    Note over Renderer: backFrame = frontFrame<br/>frontFrame = newFrame
```

关键细节：
- `scheduleRender` 通过 `queueMicrotask` 延迟到 React layout effects 之后执行（避免 cursorDeclaration 滞后一帧）
- throttle 使用 lodash 的 `throttle(fn, 16ms, { leading: true, trailing: true })`
- 代际池重置：每 5 分钟重置 CharPool / HyperlinkPool，防止长会话内存无限增长

---

## 核心模块详解

### TypeScript Yoga 布局引擎

Claude Code 没有使用 Yoga 的 WASM 版本，而是自研了纯 TypeScript 移植（`src/native-ts/yoga-layout/`）。

选择纯 TS 的原因（源码注释）：
> The TS yoga-layout port is synchronous — no WASM loading, no linear memory growth, so no preload/swap/reset machinery is needed.

文件结构：
- `src/native-ts/yoga-layout/index.ts` - 完整的 Flexbox 算法实现
- `src/ink/layout/yoga.ts` - Yoga 适配器，封装为 `YogaLayoutNode`（实现 `LayoutNode` 接口）
- `src/ink/layout/node.ts` - `LayoutNode` 接口定义
- `src/ink/layout/engine.ts` - 工厂函数 `createLayoutNode()`
- `src/ink/layout/geometry.ts` - 几何类型（Point / Rectangle / Size）

支持的 Flexbox 属性：
- flex-direction (row/column + reverse), flex-grow / flex-shrink / flex-basis
- justify-content (全部 6 个值), align-items / align-self (stretch, flex-start, center, flex-end)
- flex-wrap (nowrap / wrap / wrap-reverse), align-content
- width / height / min / max (point, percent, auto), margin / padding / border / gap
- overflow (visible / hidden / scroll), position (relative / absolute)
- display (flex / none / contents)

### react-reconciler 自定义渲染器

`src/ink/reconciler.ts` 使用 `react-reconciler` 创建自定义渲染器，将 React 组件树映射到终端 DOM。

宿主元素类型：`ink-root` / `ink-box` / `ink-text` / `ink-virtual-text` / `ink-link` / `ink-progress` / `ink-raw-ansi`

核心映射关系：
- `createInstance` → 创建 DOMElement + 应用 props + 创建 Yoga 节点 + 应用样式
- `commitUpdate` → diff 新旧 props，增量更新样式到 Yoga 节点
- `resetAfterCommit` → 触发 `onComputeLayout()`（Yoga 布局计算） → `onRender()`（渲染）
- `hideInstance` / `unhideInstance` → `Display.None` / `Display.Flex`
- `removeChild` → 清理 Yoga 节点（`freeRecursive()`），触发 FocusManager 处理

DOM 模型（`src/ink/dom.ts`）：
- `DOMElement` 持有 `yogaNode`（布局节点）、`childNodes`、`style`、`textStyles`
- `TextNode` 纯文本节点，文本内容变更触发 Yoga `markDirty()`
- 内置脏标记传播：`markDirty()` 沿祖先链向上传播

### 双缓冲屏幕

- `frontFrame` - 当前显示在终端的帧（上次渲染结果）
- `backFrame` - 上一帧的前帧（被重用为下一帧的缓冲区，减少分配）
- 每帧结束后交换：`backFrame = frontFrame; frontFrame = newFrame`
- Diff 算法只发送变更部分到终端，跳过相同单元格

Frame 结构包含：
- `screen: Screen` - 屏幕缓冲区
- `viewport: Size` - 视口尺寸
- `cursor: Cursor` - 光标状态
- `scrollHint` - DECSTBM 滚动优化提示（alt-screen 专用）
- `scrollDrainPending` - ScrollBox 是否有未处理的滚动

### 共享池设计

三个池通过字符串驻留（interning）减少内存分配：

**CharPool**: 
- ASCII 字符用 `Int32Array` 直接映射（charCode → index，O(1) 查找）
- 非 ASCII 字符用 `Map<string, number>` 查找
- 共享池使得跨 Screen 的 ID 有效，blit 可直接复制 ID

**StylePool**: 
- bit 0 编码"样式在空格字符上是否产生可见效果"
- 可见效果包括：背景色（SGR 49m）、反色（SGR 27m）、下划线（SGR 24m）、删除线（SGR 29m）、上划线（SGR 55m）
- `transition(fromId, toId)` 缓存 ANSI 转换字符串，同一对样式组合只计算一次
- 专用方法：`withInverse()`（选区反色）、`withCurrentMatch()`（当前搜索命中高亮：反色+粗体+黄色+下划线）、`withSelectionBg()`（选区背景色覆盖）

**HyperlinkPool**: 
- 超链接字符串驻留，index 0 表示无超链接

**代际池重置**（`resetPools()`）：
- 每 5 分钟创建新的 CharPool / HyperlinkPool
- 通过 `migrateScreenPools()` 将旧池 ID 迁移到新池
- 防止长会话中池无限增长

### StylePool 的位编码技巧

```typescript
// styleId 的 bit 0 编码"样式在空格上是否可见"
id = (rawId << 1) | (hasVisibleSpaceEffect(styles) ? 1 : 0)
// 从 id 恢复样式：无符号右移 1 位去除 bit 0
styles = this.styles[id >>> 1]
// diff 时可以跳过不可见的空格单元格（单次位运算判断）
```

### 单元格压缩存储

Screen 使用 packed `Int32Array` 存储，每个单元格 2 个 Int32：
- word0: charId（字符池索引，32 位）
- word1: styleId[31:17] | hyperlinkId[16:2] | width[1:0]

这样设计的好处：
- 200x120 屏幕避免 24,000 个对象分配
- `diffEach` 中每单元格只需 2 次 int 加载（而非 4 次）
- `BigInt64Array.fill()` 实现批量清空

宽字符（CJK / Emoji）通过 `CellWidth` 枚举处理：
- `Narrow`（0）：单宽字符
- `Wide`（1）：双宽字符（占 2 列）
- `SpacerTail`（2）：宽字符第二列的占位符
- `SpacerHead`（3）：软换行时宽字符跨行的头部占位符

### Diff 优化器

`src/ink/optimizer.ts` 对 Diff[] 做单趟优化：
- 删除空 stdout / 零位移 cursorMove / 零行 clear
- 合并连续 cursorMove（累加 dx/dy）
- 合并连续 cursorTo（只保留最后一个）
- 拼接连续 styleStr（ANSI 转换不能丢弃中间步骤）
- 去重连续相同 URI 的 hyperlink
- 消解 cursorHide + cursorShow 对

### 事件系统

`src/ink/events/` 目录实现了完整的事件处理：
- `dispatcher.ts` - 事件分发器，集成 react-reconciler 的 `discreteUpdates`
- `keyboard-event.ts` - 键盘事件
- `click-event.ts` - 鼠标点击事件
- `focus-event.ts` - 焦点事件
- `input-event.ts` - 输入事件
- `terminal-focus-event.ts` - 终端窗口焦点事件
- `terminal-event.ts` - 终端事件基类
- `event-handlers.ts` - 事件处理函数映射（哪些 prop 是事件处理器）

### 搜索高亮渲染

`src/ink/render-to-screen.ts` 实现了独立的 React → Screen 渲染路径，用于搜索：
- `renderToScreen()` - 将单个消息组件渲染为独立 Screen，获取精确的单元格坐标
- `scanPositions()` - 扫描 Screen 中的搜索匹配位置
- `applyPositionedHighlight()` - 在 Screen 上应用当前命中高亮（黄色+粗体+下划线）

使用 `LegacyRoot` 同步渲染（非 ConcurrentRoot），每次调用约 1-3ms。

### ANSI 终端 I/O

`src/ink/termio/` 目录封装了底层终端控制：
- `ansi.ts` - ANSI 转义序列常量
- `csi.ts` - CSI 序列（光标移动、滚动区域、清除）
- `osc.ts` - OSC 序列（超链接 OSC 8）
- `sgr.ts` - SGR 序列（颜色/样式）
- `esc.ts` - ESC 序列
- `dec.ts` - DEC 私有序列
- `parser.ts` - 终端响应解析
- `tokenize.ts` - ANSI 序列分词

### 节点缓存

`src/ink/node-cache.ts` 缓存每个渲染节点的布局边界：
- `CachedLayout` 存储节点的绝对位置和尺寸
- 用于 ScrollBox 视口剔除优化（O(dirty) 而非 O(mounted)）
- `pendingClears` 跟踪被移除的子节点需要清除的区域
- 绝对定位节点的移除会触发 blit 禁用（防止跨子树像素恢复）

---

## 深度分析：什么设计解决了什么问题

### 设计1: 为什么自研 Ink 而非使用现成库？

**问题**：现成的 Ink 库不支持 Claude Code 所需的特性（虚拟滚动、选择系统、ANSI 解析、Yoga 布局）。

**方案**：基于 react-reconciler 自研完整渲染管线。

**价值**：完全控制渲染行为，实现双缓冲、diff 最小化、共享池等优化。

### 设计2: 为什么自研 Yoga TS 移植而非使用 WASM 版本？

**问题**：WASM 版本需要异步加载、线性内存管理、预加载/交换/重置机制。

**方案**：纯 TypeScript 实现 Flexbox 算法的子集。

**价值**：同步 API、无内存管理开销、导入即用、与 JS 生态无缝集成。

### 设计3: 共享池 + 位编码减少内存分配和渲染开销

**问题**：频繁创建/销毁样式对象导致 GC 压力；diff 时需要逐个判断空格单元格是否可见。

**方案**：CharPool/StylePool/HyperlinkPool 字符串驻留；StylePool bit 0 编码空间可见性。

**价值**：在长会话中显著降低 GC 频率和内存峰值；diff 空格跳过只需一次位运算。

### 设计4: 代际池重置防止内存泄漏

**问题**：共享池只增不减，长会话中池会无限增长。

**方案**：每 5 分钟创建新池，迁移旧池 ID 到新池，旧池可被 GC 回收。

**价值**：O(cells) 迁移成本在 5 分钟间隔下可忽略，内存使用保持稳定。

### 设计5: packed Int32Array 单元格存储

**问题**：200x120 屏幕 = 24,000 个单元格，用对象存储会产生大量 GC 压力。

**方案**：每单元格 2 个 Int32（charId + packed(styleId|hyperlinkId|width)），BigInt64 批量操作。

**价值**：零对象分配、连续内存布局有利于 CPU 缓存和未来 SIMD 优化。

### 设计6: DECSTBM 滚动优化

**问题**：ScrollBox 滚动时重绘整个滚动区域代价高。

**方案**：利用终端硬件滚动（CSI n S/T），配合 DECSTBM 设置滚动区域。

**价值**：只传输新行内容而非整个区域，显著减少滚动时的终端写入量。

---

## 相关文档

- [13-前端交互-CLI系统.md](./13-前端交互-CLI系统.md)
- [14-前端交互-REPL屏幕系统.md](./14-前端交互-REPL屏幕系统.md)
- [15-前端交互-ReactUI组件系统.md](./15-前端交互-ReactUI组件系统.md)
