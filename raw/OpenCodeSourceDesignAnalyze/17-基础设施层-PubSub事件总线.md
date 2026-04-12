# 基础设施层 - PubSub 事件总线

## 定位与职责

PubSub 事件总线是 opencode-ai 的核心通信基础设施。后端服务（session、message、agent、permission、history、logging）全部通过它向 TUI 层推送状态变更，实现了"服务只管写、UI 只管读"的单向数据流。

整个 pubsub 包只有两个文件（`broker.go` 约 117 行 + `events.go` 约 28 行），但支撑了六个服务的全部实时通信需求。

## Broker 泛型设计

### 核心数据结构

```go
type Broker[T any] struct {
    subs      map[chan Event[T]]struct{}  // 订阅者 channel 集合
    mu        sync.RWMutex               // 读写锁
    done      chan struct{}              // 关闭信号
    subCount  int                        // 订阅者计数
    maxEvents int                        // 最大事件数（预留字段）
}
```

类型参数 `T` 决定了每个 Broker 实例携带的 payload 类型。编译时即可保证 session 服务不会收到 message 类型的事件，消除了运行时类型断言的风险。

### 为什么用泛型而不是 `interface{}`

项目中有六种完全不同的事件载荷（Session、Message、AgentEvent、PermissionRequest、File、LogMessage）。如果用 `interface{}`，发布端可以塞入任意类型，订阅端必须做类型断言，断言失败在运行时才会暴露。泛型把这个检查前移到了编译期。

此外，泛型让每个服务自然拥有自己的 Broker 实例，类型参数不同就绝不会混淆，不需要额外的 topic 字符串或路由逻辑。

## 事件类型体系

```go
type EventType string

const (
    CreatedEvent EventType = "created"
    UpdatedEvent EventType = "updated"
    DeletedEvent EventType = "deleted"
)

type Event[T any] struct {
    Type    EventType
    Payload T
}
```

三种事件类型对应资源的生命周期操作。设计上做了有意识的简化：没有 BeforeCreate / AfterCreate 的区分，没有事件传播链，没有优先级。

各服务对这三种事件的使用模式高度一致：

| 服务 | CreatedEvent | UpdatedEvent | DeletedEvent |
|------|-------------|-------------|-------------|
| session | Create / CreateTitleSession / CreateTaskSession | Save | Delete |
| message | Create | Update | Delete |
| history | Create / CreateVersion | Update | Delete |
| permission | Request | - | - |
| agent | Run 完成后 / Summarize 各阶段 | - | - |
| logging | 每条持久化日志 | - | - |

注意 agent 服务虽然也用 `CreatedEvent` 发布事件，但它的 AgentEvent 内部有自己的 `AgentEventType` 子类型（Error / Response / Summarize），是两层分类的混合设计。

## 订阅者管理

### Subscribe 流程

```go
func (b *Broker[T]) Subscribe(ctx context.Context) <-chan Event[T] {
    // 1. 如果已关闭，返回一个立即关闭的 channel
    // 2. 创建带缓冲的 channel（bufferSize = 64）
    // 3. 注册到 subs map
    // 4. 启动 goroutine 监听 ctx.Done，自动清理
    sub := make(chan Event[T], bufferSize)
    b.subs[sub] = struct{}{}
    go func() {
        <-ctx.Done()
        delete(b.subs, sub)
        close(sub)
    }()
    return sub
}
```

关键设计决策：

1. **channel 即标识符**：用 channel 本身作为 map 的 key，不需要额外的 subscriber ID。Go 的 channel 是引用类型，天然可比较。

2. **缓冲区大小 64**：硬编码的常量。对于 message 更新这类高频事件（流式响应时每收到一个 token delta 就会触发 UpdatedEvent），64 的缓冲提供了足够的弹性空间。

3. **context 驱动的自动清理**：订阅者的生命周期完全由传入的 ctx 控制。ctx 取消时，goroutine 自动从 subs map 中移除该 channel 并关闭它。不需要订阅者显式调用 Unsubscribe。

4. **匿名结构体值 `struct{}{}`**：map 的 value 用零大小类型，表明这是一个集合而非映射，语义清晰且零内存开销。

### Shutdown 流程

```go
func (b *Broker[T]) Shutdown() {
    close(b.done)          // 防止新的 Publish 和 Subscribe
    for ch := range b.subs {
        delete(b.subs, ch)
        close(ch)          // 通知所有订阅者
    }
}
```

Shutdown 关闭 done channel 后，Publish 会立即返回（select 到 `done`），Subscribe 会返回一个已关闭的空 channel。然后逐一关闭所有订阅者 channel。这是优雅退出的标准模式。

## 发布机制与背压策略

```go
func (b *Broker[T]) Publish(t EventType, payload T) {
    // 1. 读锁检查 done
    // 2. 快照当前订阅者列表（避免持锁发送）
    // 3. 释放锁后，非阻塞发送到每个订阅者
    for _, sub := range subscribers {
        select {
        case sub <- event:
        default:            // channel 满了就丢弃
        }
    }
}
```

这是整个 PubSub 系统最关键的设计决策：**非阻塞发布，丢弃慢消费者的事件**。

### 为什么选择丢弃而非等待

流式 AI 响应场景中，token delta 事件频率极高。如果 Publish 因为某个订阅者处理不过来而阻塞，会导致：

- 发布者（通常是 Agent 循环中的事件处理）被阻塞
- LLM streaming 响应的 goroutine 卡住
- 连锁阻塞整个 agent 循环

在"实时 UI 更新"这个场景下，丢弃中间状态是可接受的：用户看到的是最终状态，中间的 token delta 丢几帧不影响体验。

### 快照策略

Publish 先在锁内复制一份订阅者列表（`make([]chan Event[T], 0, len(b.subs))`），然后释放锁再发送。这避免了在发送过程中长时间持有锁，不会阻塞并发的 Subscribe/Unsubscribe 操作。

## Embedding 模式

所有服务都通过嵌入 `*pubsub.Broker[T]` 来获得发布/订阅能力：

```go
// session 服务
type service struct {
    *pubsub.Broker[Session]
    q db.Querier
}

// message 服务
type service struct {
    *pubsub.Broker[Message]
    q db.Querier
}

// agent 服务
type agent struct {
    *pubsub.Broker[AgentEvent]
    sessions session.Service
    messages message.Service
    // ...
}
```

### 好处

1. **零样板代码**：服务无需重写 Subscribe / Publish / Shutdown，嵌入后直接拥有这些方法。
2. **接口契约自动满足**：服务接口声明 `pubsub.Suscriber[T]`（注意代码中的拼写），嵌入 Broker 后自动实现。
3. **调用自然**：在服务内部直接写 `s.Publish(pubsub.CreatedEvent, session)`，不需要额外的 broker 字段引用。

### 代价

1. **字段名冲突风险**：如果 Broker 未来增加的字段与服务本身的字段同名会产生歧义。当前因为 Broker 只暴露方法而非字段，这个问题不存在。
2. **生命周期耦合**：Broker 的 Shutdown 与服务的生命周期绑定，无法独立重启 PubSub 通道。
3. **单 Broker 实例**：每个服务只能有一个 Broker，因为 Go 不支持同类型字段的多重嵌入。当前架构下这不是问题。

## Suscriber 接口（含拼写偏差）

```go
type Suscriber[T any] interface {
    Subscribe(context.Context) <-chan Event[T]
}
```

注意接口名是 `Suscriber`（少了一个 b）。这个拼写错误贯穿整个代码库（所有 Service 接口都嵌入了它），属于技术债但不影响功能。修改需要重命名所有引用处。

## 与 Bubble Tea 的桥接

这是 PubSub 系统最精巧的部分。后端的 Go channel 事件如何变成 Bubble Tea 的 `tea.Msg`？答案在 `cmd/root.go` 的 `setupSubscriptions` 函数中。

### 桥接架构

```text
后端服务.Publish()
    |
    v
Broker[Session] -----> chan Event[Session]  (订阅者 channel)
    |
    v
setupSubscriber goroutine
    |  将 Event[T] 作为 tea.Msg 转发
    v
合并 channel (chan tea.Msg, buffer=100)
    |
    v
TUI message handler goroutine
    |  program.Send(msg)
    v
Bubble Tea Update 循环
```

### setupSubscriber 泛型桥接函数

```go
func setupSubscriber[T any](
    ctx context.Context,
    wg *sync.WaitGroup,
    name string,
    subscriber func(context.Context) <-chan pubsub.Event[T],
    outputCh chan<- tea.Msg,
) {
    subCh := subscriber(ctx)
    for {
        select {
        case event := <-subCh:
            var msg tea.Msg = event    // Event[T] 隐式转为 tea.Msg
            outputCh <- msg             // 发送到合并 channel
        }
    }
}
```

这个函数利用 Go 泛型统一了所有服务的桥接逻辑。无论 `T` 是 Session、Message 还是 AgentEvent，都能用同一个函数框架处理。`Event[T]` 之所以能赋值给 `tea.Msg`（即 `interface{}`），是因为 `Event[T]` 是具体类型，天然满足空接口。

### 五路合并订阅

```go
ch := make(chan tea.Msg, 100)
setupSubscriber(ctx, &wg, "logging",     logging.Subscribe,           ch)
setupSubscriber(ctx, &wg, "sessions",    app.Sessions.Subscribe,      ch)
setupSubscriber(ctx, &wg, "messages",    app.Messages.Subscribe,      ch)
setupSubscriber(ctx, &wg, "permissions", app.Permissions.Subscribe,   ch)
setupSubscriber(ctx, &wg, "coderAgent",  app.CoderAgent.Subscribe,    ch)
```

五个独立的订阅 goroutine，各自从自己服务的 Broker 订阅，全部写入同一个 `chan tea.Msg`（缓冲 100）。然后由 TUI message handler 统一 `program.Send(msg)` 推入 Bubble Tea 的事件循环。

### TUI 侧的模式匹配

在 `tui.go` 的 `Update` 方法中，通过 Go 类型断言分发不同事件：

```go
case pubsub.Event[logging.LogMessage]:      // 日志事件
case pubsub.Event[permission.PermissionRequest]: // 权限请求
case pubsub.Event[agent.AgentEvent]:         // Agent 事件
case pubsub.Event[session.Session]:          // Session 事件
```

Go 的 type switch 让每种子类型自然路由到对应的处理逻辑，编译器保证不会遗漏。

### 双层背压保护

整个链路中有两层背压保护：

1. **Broker 层**：Publish 非阻塞，channel 满则丢弃
2. **桥接层**：`setupSubscriber` 向合并 channel 发送时，有 2 秒超时保护

```go
select {
case outputCh <- msg:
case <-time.After(2 * time.Second):
    logging.Warn("message dropped due to slow consumer", "name", name)
case <-ctx.Done():
    return
}
```

第二层保护确保即使 Bubble Tea 处理较慢（比如正在渲染复杂 UI），桥接 goroutine 也不会永久阻塞。

## 生命周期管理全貌

```text
应用启动
  |
  v
app.New() -- 各服务初始化，各自创建 Broker 实例
  |
  v
setupSubscriptions() -- 创建合并 channel + 五个订阅 goroutine
  |
  v
program.Run() -- Bubble Tea 主循环
  |
  v  用户退出
  |
  v
cleanup()
  |-- app.Shutdown()     // LSP 客户端等资源清理
  |-- cancelSubs()       // 取消订阅 context
  |   |-- 各订阅 goroutine 退出
  |   |-- Broker.Subscribe 的清理 goroutine 退出
  |   |-- 合并 channel 关闭
  |-- tuiCancel()        // TUI handler 退出
  |-- tuiWg.Wait()       // 等待所有 goroutine 结束
```

值得注意的是，当前 `app.Shutdown()` 并没有显式调用各服务 Broker 的 `Shutdown()`。服务的 Broker 清理依赖于订阅者 context 取消后 channel 被关闭，而非 Broker 自身的 Shutdown。这意味着如果某个 Broker 没有订阅者，它的 done channel 永远不会被关闭。在长期运行的服务中这可能导致 goroutine 泄漏，但在 CLI 工具的场景下（进程退出即清理）不是实际问题。

## 设计精妙之处

1. **极简但够用**：整个 pubsub 包 145 行代码，覆盖了六个服务的全部实时通信需求。没有 topic 路由、没有事件过滤、没有优先级队列，但项目确实不需要这些。

2. **类型安全的泛型**：编译期保证每种事件的类型正确，消除了传统 pubsub 系统中最常见的运行时错误（类型断言失败）。

3. **context 驱动的生命周期**：订阅者的清理完全依赖 Go 的 context 机制，无需显式 Unsubscribe 调用，减少了忘记清理的风险。

4. **Embedding 零成本复用**：服务嵌入 Broker 后直接拥有 Pub/Sub 能力，无需额外的适配代码。

5. **双层背压保护**：Broker 层的 drop + 桥接层的 timeout，两层防护确保后端服务不会被 UI 阻塞。

## 局限

1. **无事件过滤**：所有订阅者收到所有事件。当 session 数量增多时，TUI 会收到所有 session 的变更通知，需要在 TUI 侧自行过滤。

2. **maxEvents 字段未使用**：Broker 定义了 `maxEvents` 字段，`NewBrokerWithOptions` 接受这个参数，但从未在任何地方使用。可能是预留的事件历史缓冲功能。

3. **Suscriber 拼写**：接口名缺少字母 'b'，贯穿全代码库。

4. **缺少显式 Shutdown 调用链**：`app.Shutdown()` 不调用各服务 Broker 的 `Shutdown()`，依赖进程退出清理。在 CLI 场景下足够，但如果 opencode 被嵌入其他长时间运行的应用中会有问题。

5. **丢弃策略不可配置**：慢消费者的事件被静默丢弃，无法切换为阻塞或其他策略。对于权限请求这类不能丢弃的事件，需要依赖足够的缓冲区大小。
