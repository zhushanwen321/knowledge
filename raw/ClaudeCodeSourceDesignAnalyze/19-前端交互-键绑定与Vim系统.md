# 19-前端交互-键绑定与Vim系统

> 18个上下文 + 和弦序列 + Vim状态机 + 用户自定义绑定

---

## 系统概述

键绑定系统提供完整的键盘交互控制：18 个命名上下文、多步和弦序列、完整的 Vim 编辑模式，以及用户自定义绑定（目前 gated 到 Anthropic 内部）。

源码结构：
- `keybindings/` -- 14 个模块，覆盖解析、解析器、验证、热重载、React 集成
- `vim/` -- 5 个模块，覆盖状态机、motions、operators、text objects

---

## 键绑定系统

### 上下文机制

**18 个命名上下文**（`schema.ts` 中的 `KEYBINDING_CONTEXTS`）：

| 上下文 | 触发条件 | 典型绑定 |
|--------|----------|----------|
| Global | 始终活跃 | ctrl+c/d/l/t/r |
| Chat | 输入框聚焦 | enter/escape/up/down |
| Autocomplete | 自动补全菜单可见 | tab/escape/up/down |
| Confirmation | 确认/权限对话框 | y/n/enter/escape |
| Select | 列表选择组件聚焦 | j/k/enter/escape |
| Settings | 设置菜单打开 | /搜索、space切换 |
| Help | 帮助覆盖层 | escape |
| Transcript | 查看转录 | ctrl+e/q/escape |
| HistorySearch | ctrl+r 历史搜索 | ctrl+r/tab/enter |
| Task | 前台任务运行 | ctrl+b |
| ThemePicker | 主题选择器 | ctrl+t |
| Tabs | 标签导航 | tab/shift+tab/方向键 |
| Attachments | 图片附件导航 | 方向键/backspace/escape |
| Footer | 页脚指示器聚焦 | 方向键/enter/escape |
| MessageSelector | 消息选择器（回退） | j/k/enter |
| DiffDialog | diff 对话框 | 方向键/enter/escape |
| ModelPicker | 模型选择器 | 左/右 |
| Plugin | 插件对话框 | space/i |

另有 `MessageActions` 上下文（通过 `MESSAGE_ACTIONS` feature flag 有条件启用）。

**优先级机制**：不是严格层次继承，而是 **扁平注册制**。组件通过 `useRegisterKeybindingContext('ThemePicker')` 在 mount 时注册活跃上下文，unmount 时注销。解析时收集所有活跃上下文 + 当前组件上下文 + Global，在同一列表中查找匹配。用户自定义绑定追加到默认绑定之后，**后匹配者覆盖先匹配者**（last-wins）。

### 和弦序列

支持多步和弦如 `ctrl+x ctrl+k`（chat:killAgents）、`ctrl+x ctrl+e`（chat:externalEditor）。

解析流程（`resolver.ts`）：
1. 收集当前活跃上下文的所有绑定
2. 检查当前按键序列是否是某个更长和弦的前缀 -- 用 `chordWinners` Map 按 chord 字符串分组，支持 null 覆盖（unbinding）也能阻止前缀等待
3. 如果是前缀且有非 null 的更长和弦，返回 `chord_started` + 挂起状态
4. 否则检查精确匹配（同样 last-wins）
5. 无匹配且已有挂起和弦则 `chord_cancelled`

**ChordInterceptor**：一个全局组件，在 React 组件树最上层注册 `useInput`，在所有子组件的输入处理之前拦截。这防止了和弦的第二键被 PromptInput 等组件吞掉。仅在完成和弦时（wasInChord=true）才调用 handler 并停止传播。

**超时**：1000ms（`CHORD_TIMEOUT_MS`）。超时后清除挂起状态，和弦取消。用 `pendingChordRef`（ref）保证同步读取不等待 React 重渲染。

### 用户自定义绑定

**文件路径**：`~/.claude/keybindings.json`

**格式**：
```json
{
  "$schema": "https://www.schemastore.org/claude-code-keybindings.json",
  "bindings": [
    {
      "context": "Chat",
      "bindings": {
        "ctrl+s": "chat:submit",
        "enter": null
      }
    }
  ]
}
```

- `null` 值解除绑定（unbind）。解析器遇到 action=null 返回 `{ type: 'unbound' }`，停止传播
- 支持 `command:xxx` 格式绑定斜杠命令（如 `command:help`），但只允许在 Chat 上下文
- 用户绑定追加到默认绑定之后，自然覆盖

**热重载**：通过 chokidar 监听文件变化，500ms 写入稳定阈值后重新加载，通过 signal 通知所有订阅者。

**当前限制**：用户自定义功能通过 GrowthBook feature gate `tengu_keybinding_customization_release` 控制，目前仅 Anthropic 员工可用。

### 保留键

某些键不可或不应重绑定（`reservedShortcuts.ts`）：

- **不可重绑定**（error）：ctrl+c（中断）、ctrl+d（退出）、ctrl+m（终端中等同 Enter）
- **终端保留**（warning）：ctrl+z（SIGTSTP）、ctrl+\（SIGQUIT）
- **macOS 保留**（error）：cmd+c/v/x/q/w/tab/space

### 平台差异处理

- **图片粘贴**：Windows 用 alt+v（ctrl+v 是系统粘贴），其他平台用 ctrl+v
- **模式切换**：Windows Terminal 在旧版本不支持 shift+tab（modifier-only chords 需 VT mode），检测 Node >=22.17.0 或 Bun >=1.2.23 才用 shift+tab，否则回退到 meta+m
- **修饰键显示**：macOS 显示 opt/cmd，其他平台显示 alt/super

### 验证系统

`validate.ts` 在加载用户绑定时运行多层检查：
1. JSON 结构校验（必须是 `{ "bindings": [...] }`）
2. 上下文名有效性（必须在 18 个合法名称中）
3. 按键语法校验
4. 动作名有效性（内置动作或 command: 前缀）
5. 同一上下文内重复键检测（JSON.parse 会静默丢弃前面的值，需检查原始字符串）
6. 保留键冲突检测
7. voice:pushToTalk 的裸字母键警告

问题通过 notification 系统展示，引导用户运行 `/doctor` 查看详情。

### React 集成

- **`useKeybinding(action, handler, options)`**：单绑定 hook，组件上下文 + 活跃上下文 + Global
- **`useKeybindings(handlers, options)`**：多绑定 hook，减少 useInput 调用次数
- **`useRegisterKeybindingContext(context)`**：注册活跃上下文（mount/unmount 自动管理）
- **`useShortcutDisplay(action)`**：获取动作的显示文本（如 "ctrl+t"），用于 UI 提示

---

## Vim 系统

### 状态机设计

两层结构（`types.ts`）：

```mermaid
stateDiagram-v2
    [*] --> idle

    idle --> count: 输入 1-9
    idle --> operator: 输入操作符 d/c/y
    idle --> find: 输入 f/F/t/T
    idle --> g: 输入 g
    idle --> operatorG: 操作符后输入 g
    idle --> replace: 输入 r
    idle --> indent: 输入 >/<
    idle --> idle: 输入 0/^/$/h/l 等

    count --> count: 继续输入 0-9
    count --> operator: 数字后输入操作符
    count --> idle: 输入 motion
    count --> find: 数字后输入 f/F/t/T
    count --> g: 数字后输入 g
    count --> replace: 数字后输入 r
    count --> indent: 数字后输入 >/<

    operator --> operatorCount: 操作符后输入数字
    operator --> operatorFind: 操作符后输入 f/F/t/T
    operator --> operatorTextObj: 操作符后输入 i/a
    operator --> idle: 输入 motion (dd/cc/yy 等)

    operatorCount --> operatorCount: 继续输入数字
    operatorCount --> idle: 输入 motion
    operatorCount --> operatorFind: 数字后输入 f/F/t/T
    operatorCount --> operatorTextObj: 数字后输入 i/a

    operatorFind --> idle: 输入查找字符
    operatorTextObj --> idle: 输入文本对象类型

    find --> idle: 输入查找字符

    g --> idle: 输入子命令 (如 gg)

    operatorG --> idle: 输入 g 命令

    replace --> idle: 输入替换字符

    indent --> idle: 输入重复标记

    idle --> [*]: Esc 退出
    operator --> [*]: Esc 取消
    count --> [*]: Esc 取消
```

**CommandState 的 11 种状态**（discriminated union，字段名为 `type`）：

| 状态 | 等待的输入 | 携带数据 |
|------|-----------|----------|
| idle | 命令起始 | 无 |
| count | 数字后缀 | digits: string |
| operator | 操作符后的 motion/scope | op: Operator, count |
| operatorCount | 操作符后的数字 | op, count, digits |
| operatorFind | 操作符后的查找字符 | op, count, find: FindType |
| operatorTextObj | 操作符后的文本对象类型 | op, count, scope: TextObjScope |
| find | f/F/t/T 后的字符 | find: FindType, count |
| g | g 后的子命令 | count |
| operatorG | 操作符后 g 命令 | op, count |
| replace | r 后的替换字符 | count |
| indent | >/< 后的重复 | dir: '>' or '<', count |

TypeScript 的 switch 穷举检查确保每个状态都有对应处理。

### 状态转换（transitions.ts）

主函数 `transition(state, input, ctx)` 按 state.type 分发到 11 个转换函数。核心逻辑：

- **idle + [1-9]** -> count；**0** 是行首 motion 不是数字
- **count + [0-9]** -> 累积数字（MAX_VIM_COUNT = 10000）
- **operator + 同操作符首字母** -> 行操作（dd/cc/yy）
- **operator + [ia]** -> operatorTextObj（等待 w/W/"/'/etc.）
- **operator + [fFtT]** -> operatorFind（等待目标字符）
- **任何无效输入** -> 回到 idle

### 操作符与 Motion

三种操作符：`delete | change | yank`

支持的 motion（`motions.ts`）：
- 基础移动：h/l/j/k/gj/gk
- 词移动：w/b/e/W/B/E
- 行位置：0/^/$
- 行跳转：G/gg

Motion 分两类：
- **inclusive**（e/E/$）：包含目标字符
- **linewise**（j/k/G/gg）：操作整行

### 文本对象（textObjects.ts）

支持 `i`（inner）和 `a`（around）两种 scope：
- 词对象：iw/iW/aw/aW
- 引号对象：i"/a"/i'/a'/i`/a`
- 括号对象：i(/a(/i[/a[/i{/a{i</a<
- 简写：b=(, B={

### 持久状态

`PersistentState` 跨命令存活：
- `lastChange`：记录最近一次变更（用于 dot-repeat），类型涵盖 insert/operator/operatorTextObj/operatorFind/replace/x/toggleCase/indent/openLine/join
- `lastFind`：{ type: FindType, char: string }，用于 ;/,
- `register` + `registerIsLinewise`：剪贴板寄存器

### 插入模式

INSERT 模式追踪 `insertedText`，退出时作为 insert 类型的 RecordedChange 记录到 lastChange，使 dot-repeat 可以重放。

---

## 相关文档

- [18-前端交互-输入系统.md](./18-前端交互-输入系统.md) -- 底层输入事件
- [16-前端交互-ReactHooks系统.md](./16-前端交互-ReactHooks系统.md) -- hooks 基础设施
- [13-前端交互-CLI系统.md](./13-前端交互-CLI系统.md) -- 终端 VT mode 相关
