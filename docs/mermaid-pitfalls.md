# Mermaid 常见渲染错误与避坑指南

基于对 138 个 Mermaid 图表的审查，提炼出以下容易犯错的情况。

## 1. 节点标签中的特殊字符必须用双引号包裹

Mermaid 的 `()[]{}|` 等字符是语法符号。如果标签内容包含这些字符，必须用双引号包裹，否则解析器会将其当作语法结构处理。

### 错误示例

```text
graph TD
    A[函数调用 foo(args)]
    B[数组 items[]]
    C[位运算 x | y]
    D[对象 hash@v{version}]
```

### 正确写法

```mermaid
graph TD
    A["函数调用 foo(args)"]
    B["数组 items[]"]
    C["位运算 x | y"]
    D["对象 hash@v{version}"]
```

### 需要双引号包裹的字符

| 字符 | 在 Mermaid 中的含义 | 出现在标签中时的风险 |
|------|-------------------|-------------------|
| `()` | 圆角节点定义 `A(Text)` | 被解析为节点类型 |
| `[]` | 方框节点定义 `A[Text]` | 被解析为节点边界 |
| `{}` | 菱形节点定义 `A{Text}` | 被解析为判断节点 |
| `\|` | 边标签分隔符 `A -->\|label\| B` | 被解析为边标签 |
| `<>` | 旗帜节点定义 `A>Text]` | 被解析为节点类型 |

### 记忆规则

**标签中出现了编程相关的符号（括号、方括号、花括号、管道符、尖括号），一律加双引号。**

---

## 2. style 语句必须小写且放在 subgraph 外部

`Style`（大写 S）不是 Mermaid 关键字，正确写法是小写 `style`。且 `style` 语句必须放在 `subgraph...end` 块的外部。

### 错误示例

```text
graph TB
    subgraph "系统架构"
        A[模块A] --> B[模块B]
        Style A fill:#e1f5fe
        Style B fill:#e8f5e9
    end
```

### 正确写法

```mermaid
graph TB
    subgraph "系统架构"
        A[模块A] --> B[模块B]
    end
    style A fill:#e1f5fe
    style B fill:#e8f5e9
```

### 为什么容易犯错

在代码中习惯性大写（如 CSS 的 `Style`、React 的 `StyleSheet`），但 Mermaid 是区分大小写的，只有 `style`（全小写）才是有效的样式语句。

---

## 3. stateDiagram-v2 的 transition 标签只允许一个冒号

在 stateDiagram-v2 中，`-->` 后面的冒号 `:` 是标签分隔符。如果标签文本本身包含冒号，会导致解析错误。

### 错误示例

```text
stateDiagram-v2
    运行 --> 归档: 单会话模式: 退出 Bridge
```

解析器会将 `单会话模式` 作为标签，`: 退出 Bridge` 被当作新的语法结构。

### 正确写法

用双引号包裹含冒号的标签：

```text
stateDiagram-v2
    运行 --> 归档: "单会话模式: 退出 Bridge"
```

双引号在 stateDiagram-v2 的 transition 标签中也不一定可靠，最安全的做法是**避免在标签中使用冒号**，用破折号替代：

```mermaid
stateDiagram-v2
    运行 --> 归档: 单会话模式 - 退出 Bridge
```

---

## 4. stateDiagram-v2 的 transition 标签中避免 `<` 和 `>=`

transition 标签中的 `<` 和 `>=` 可能与 Mermaid 解析器的内部标记产生冲突，导致难以定位的解析错误。

### 错误示例

```text
stateDiagram-v2
    A --> B: < 3次
    C --> D: consecutiveFailures >= 3
```

### 正确写法

```mermaid
stateDiagram-v2
    A --> B: 小于3次
    C --> D: consecutiveFailures大于等于3
```

用中文描述替代比较运算符。

---

## 5. stateDiagram-v2 复合状态的限制

### 5.1 复合状态到终止状态 `[*]` 的转移不能放在外部

不能从复合状态外部写 `CompositeState --> [*]`，必须把 `[*]` 转移放在复合状态内部。

### 错误示例

```text
stateDiagram-v2
    state CircuitBreaker {
        [*] --> PermanentStop
        PermanentStop --> LogData
    end
    CircuitBreaker --> [*]: Session结束
```

### 正确写法

```text
stateDiagram-v2
    state CircuitBreaker {
        [*] --> PermanentStop
        PermanentStop --> LogData
        LogData --> [*]
    end
```

### 5.2 复合状态不支持 note 语法

`note right of` 和 `note left of` 不能指向复合状态（`state GroupName { ... }`），只能指向普通状态节点。

### 5.3 节点标签中的 `<br/>` 在复合状态内可能导致解析失败

`<br/>` 在 flowchart/graph 中是安全的，但在 stateDiagram-v2 的复合状态内部节点标签中使用时，可能引发难以预测的解析错误。如果需要在复合状态内换行，优先考虑缩短文本而非使用 `<br/>`。

---

## 6. choice 语法在 stateDiagram-v2 复合状态内的限制

在 stateDiagram-v2 中，`StateName{标签}` 是 choice（选择）节点的简写语法。但这个语法在复合状态（`state GroupName { ... }`）内部可能不被支持。

### 错误示例

```text
stateDiagram-v2
    state Normal {
        A --> B{是否满足条件?}
    end
```

### 正确写法

```text
stateDiagram-v2
    state "是否满足条件?" as B <<choice>>

    state Normal {
        A --> B
    end
```

使用 `<<choice>>` 构造型来定义选择节点，可以避免在复合状态内的兼容性问题。

---

## 7. classDef 的 class 赋值中避免逗号后加空格

在 `class` 语句中，节点列表的逗号后如果加了空格，某些 Mermaid 版本会解析失败。

### 错误示例

```text
class Config, C1,C2,C3,C4 configClass
```

逗号后面的空格（`Config, C1`）可能导致解析器将 `C1` 当作新语句。

### 正确写法

```text
class Config,C1,C2,C3,C4 configClass
```

去掉逗号后的所有空格。或者分行写：

```text
class Config configClass
class C1 configClass
class C2 configClass
class C3 configClass
class C4 configClass
```

---

## 8. graph/flograph 中边标签用 `-->|label|` 而非 `--> : label`

`graph` 和 `flowchart` 语法中，边的标签必须用 `-->|标签|` 或 `-->|标签|` 格式。使用 `A --> B : 标签`（冒号分隔）是 stateDiagram 的语法，在 graph 中会报错。

### 错误示例

```text
graph TB
    A --> B : 包含
```

### 正确写法

```mermaid
graph TB
    A -->|包含| B
```

---

## 快速检查清单

编写 Mermaid 图表后，用以下清单自查：

- [ ] 所有包含 `()[]{}|<>` 的节点标签是否用了双引号？
- [ ] `style` 语句是否全小写？是否放在 `subgraph...end` 外部？
- [ ] stateDiagram 的 transition 标签中是否只有一个冒号？（或完全没有冒号）
- [ ] stateDiagram 的 transition 标签中是否避免了 `<` 和 `>=`？
- [ ] choice 节点在复合状态内是否用了 `<<choice>>` 语法？
- [ ] 复合状态的 `[*]` 终止转移是否放在复合状态内部？
- [ ] 复合状态的 note 是否指向普通节点而非复合状态？
- [ ] 复合状态内部的节点标签是否避免使用 `<br/>`？
- [ ] `class` 语句的节点列表中逗号后是否没有空格？
