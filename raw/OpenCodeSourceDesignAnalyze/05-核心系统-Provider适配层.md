# 05 - 核心系统：Provider 适配层

Provider 适配层是 OpenCode 与 LLM 世界交互的边界。它将 12 个厂商路由（Anthropic、OpenAI、Gemini、Copilot、Bedrock、Azure、VertexAI、Groq、OpenRouter、X.AI、Local、Mock）统一到 3 个方法的接口之下，同时通过 5 个独立 Client 实现保留了各厂商的独特能力。

## 1. 三层结构总览

Provider 适配层由三个层次构成：

```mermaid
graph TB
    subgraph 公共接口层
        PI[Provider 接口: SendMessages StreamResponse Model]
    end

    subgraph 泛型外壳层
        BP[baseProvider C: 消息清理 委托分发]
    end

    subgraph 协议实现层
        AC[AnthropicClient]
        OC[OpenAIClient]
        GC[GeminiClient]
        CC[CopilotClient]
        BC[BedrockClient]
    end

    PI --> BP
    BP --> AC
    BP --> OC
    BP --> GC
    BP --> CC
    BP --> BC
```

上层（Agent 循环）只依赖 `Provider` 接口，完全不知道底层是哪个厂商的 SDK。`baseProvider[C]` 泛型外壳处理公共逻辑，将协议差异下沉到具体的 Client。

## 2. Provider 抽象接口

### 2.1 三个方法的接口设计

```go
type Provider interface {
    SendMessages(ctx context.Context, messages []message.Message,
        tools []tools.BaseTool) (*ProviderResponse, error)
    StreamResponse(ctx context.Context, messages []message.Message,
        tools []tools.BaseTool) <-chan ProviderEvent
    Model() models.Model
}
```

为什么是这三个方法：

- `SendMessages`：非流式调用，等待完整响应。用于不需要渐进展示的场景或内部测试。
- `StreamResponse`：流式调用，返回事件通道。Agent 循环的主路径，实时展示 LLM 输出和工具调用。
- `Model`：返回当前 Provider 绑定的模型元信息。上层需要知道模型名称、上下文窗口等信息来做上下文管理。

`SendMessages` 和 `StreamResponse` 两种模式对应 LLM 交互的基本范式。所有 Client 都必须实现这两个方法，通过内部接口 `ProviderClient` 约束：

```go
type ProviderClient interface {
    send(ctx context.Context, messages []message.Message,
        tools []tools.BaseTool) (*ProviderResponse, error)
    stream(ctx context.Context, messages []message.Message,
        tools []tools.BaseTool) <-chan ProviderEvent
}
```

`ProviderClient` 是小写开头的内部接口，不导出。外部只看到 `Provider`。

### 2.2 baseProvider 泛型外壳

```go
type baseProvider[C ProviderClient] struct {
    options providerClientOptions
    client  C
}
```

这个设计的关键在于 **类型参数 C 约束为 ProviderClient 接口**。`baseProvider` 的三个方法实现：

- `SendMessages`：清理空消息，然后委托 `p.client.send()`
- `StreamResponse`：清理空消息，然后委托 `p.client.stream()`
- `Model`：直接从 `p.options.model` 返回，所有 Provider 行为一致

为什么用泛型而不是接口组合：

1. **消除运行时类型断言**。工厂函数 `NewProvider` 根据厂商名返回 `&baseProvider[AnthropicClient]{}` 或 `&baseProvider[OpenAIClient]{}`，编译期就确定了具体 Client 类型。如果用 `interface{}` 或 `any`，每次调用都需要类型断言。
2. **Client 类型安全**。`baseProvider[AnthropicClient]` 的 `client` 字段类型是 `AnthropicClient`，不是 `ProviderClient` 接口。这意味着 Client 实现上可以拥有自己的方法集，编译器会在实例化时检查是否满足 `ProviderClient` 约束。
3. **公共逻辑只写一次**。`cleanMessages` 和 `Model()` 对所有 Provider 相同，写在 `baseProvider` 中。如果用传统嵌入（embedding），每个 Client 都需要一个嵌入结构体，效果类似但泛型在类型系统层面更精确。

代价是 `providerClientOptions` 结构体必须包含所有厂商的选项字段（`anthropicOptions`、`openaiOptions` 等），即使某个实例只会用到其中一个。这是一个可接受的耦合，因为这些选项只用于初始化阶段。

### 2.3 类型别名模式

每个 Client 定义一行类型别名：

```go
type AnthropicClient ProviderClient
type OpenAIClient    ProviderClient
type GeminiClient    ProviderClient
type CopilotClient   ProviderClient
type BedrockClient   ProviderClient
type AzureClient     ProviderClient
type VertexAIClient  ProviderClient
```

这些类型别名的作用是给泛型参数提供区分度。`baseProvider[AnthropicClient]` 和 `baseProvider[OpenAIClient]` 是不同的具体类型，编译器分别为它们生成 `SendMessages`、`StreamResponse`、`Model` 的实现代码。但源码中只需要写一份 `baseProvider` 的方法。

### 2.4 工厂函数与路由

`NewProvider` 是整个适配层的入口：

```go
func NewProvider(providerName models.ModelProvider,
    opts ...ProviderClientOption) (Provider, error) {
```

它通过 Functional Options 模式收集配置，然后根据 `providerName` 路由到对应的 Client 构造函数。配置项包括 API Key、模型、MaxTokens、系统消息，以及各厂商专属选项。

## 3. 事件流设计

### 3.1 事件类型体系

```go
const (
    EventContentStart  EventType = "content_start"
    EventContentDelta  EventType = "content_delta"
    EventContentStop   EventType = "content_stop"
    EventThinkingDelta EventType = "thinking_delta"
    EventToolUseStart  EventType = "tool_use_start"
    EventToolUseDelta  EventType = "tool_use_delta"
    EventToolUseStop   EventType = "tool_use_stop"
    EventComplete      EventType = "complete"
    EventError         EventType = "error"
    EventWarning       EventType = "warning"
)
```

10 种事件类型覆盖了 LLM 流式输出的完整生命周期。它们可以被分组为几个序列：

| 序列 | 事件 | 含义 |
|------|------|------|
| 文本生成 | ContentStart -> ContentDelta x N -> ContentStop | 普通文本输出 |
| 推理过程 | ThinkingDelta x N | Claude Thinking 模式的推理链 |
| 工具调用 | ToolUseStart -> ToolUseDelta x N -> ToolUseStop | 函数调用的参数流式构建 |
| 终止信号 | Complete | 正常结束，携带完整响应 |
| 异常信号 | Error / Warning | 错误或警告 |

`ContentStart` 和 `ContentStop` 在实际实现中只有 Gemini Client 发出了 `ContentStart`。OpenAI 和 Anthropic 的流式输出没有明确的"开始"信号，第一个 chunk 就是 delta。这意味着上层消费方不应该依赖 `ContentStart` 作为文本开始的前提条件。

### 3.2 ProviderEvent 结构

```go
type ProviderEvent struct {
    Type     EventType
    Content  string
    Thinking string
    Response *ProviderResponse
    ToolCall *message.ToolCall
    Error    error
}
```

这个结构是"胖事件"设计 -- 不同事件类型复用同一个结构体，通过 `Type` 字段区分含义。`Content` 在 `ContentDelta` 时有值，`Thinking` 在 `ThinkingDelta` 时有值，`Response` 在 `Complete` 时有值。

另一种方案是用接口 + 多态（每种事件类型一个结构体），但那会增加类型断言的复杂度。当前方案牺牲了类型安全性（编译器不会阻止你在 `Error` 事件中填充 `Content`），换来了简单的事件通道机制：`<-chan ProviderEvent`。

## 4. 统一响应与 Token 模型

```go
type ProviderResponse struct {
    Content      string
    ToolCalls    []message.ToolCall
    Usage        TokenUsage
    FinishReason message.FinishReason
}

type TokenUsage struct {
    InputTokens         int64
    OutputTokens        int64
    CacheCreationTokens int64
    CacheReadTokens     int64
}
```

四种 Token 类型的设计反映了 Anthropic 的 Prompt Caching 成本模型：缓存创建（写入缓存的 token）、缓存读取（命中缓存的 token）、普通输入、普通输出。不同厂商对这四个字段的填充能力不同：

| 厂商 | CacheCreation | CacheRead | 获取方式 |
|------|--------------|-----------|----------|
| Anthropic | 直接提供 | 直接提供 | SDK 原生字段 |
| OpenAI | 不提供（填 0） | CachedTokens | PromptTokensDetails |
| Gemini | 不直接提供 | CachedContentTokenCount | UsageMetadata |
| Copilot | 不提供（填 0） | CachedTokens | 与 OpenAI 相同 |

OpenAI 的 `InputTokens` 计算：`PromptTokens - CachedTokens`，即总输入减去缓存命中部分。

## 5. 五大 Client 实现深度分析

### 5.1 AnthropicClient：最丰富的特性支持

Anthropic Client 是特性最丰富的实现，约 470 行代码。它需要处理三个其他厂商不需要关注的能力：Prompt Caching、Thinking 模式、以及更复杂的消息块结构。

**Prompt Caching 自动注入**

Anthropic 的 Prompt Caching 通过在消息和工具定义上添加 `CacheControl: ephemeral` 标记来启用。OpenCode 的策略是自动为最近 3 条消息和最后一个工具添加缓存标记：

```go
// 消息缓存：最近 3 条
cache := false
if i > len(messages)-3 {
    cache = true
}

// 工具缓存：最后一个
if i == len(tools)-1 && !a.options.disableCache {
    toolParam.CacheControl = anthropic.CacheControlEphemeralParam{Type: "ephemeral"}
}
```

为什么是最后 3 条消息：Anthropic 要求缓存标记是连续的，并且从前往后。标记最后几条消息意味着前缀（系统消息 + 历史对话的早期部分）可以被缓存，后续请求如果前缀不变就能命中缓存。这是一种零配置的性能优化 -- 用户不需要手动开启。

系统消息始终缓存（硬编码 `CacheControl: ephemeral`），因为系统消息在每个请求中都不变，是最理想的缓存候选。

**Thinking 模式的动态激活**

```go
if messageContent != "" && a.options.shouldThink != nil &&
    a.options.shouldThink(messageContent) {
    thinkingParam = anthropic.ThinkingConfigParamOfEnabled(
        int64(float64(a.providerOptions.maxTokens) * 0.8))
    temperature = anthropic.Float(1)
}
```

Thinking 模式有两个特殊约束：
1. 启用 Thinking 时 temperature 必须设为 1（Anthropic API 强制要求）
2. Thinking 的 budget 设为 maxTokens 的 80%，剩余留给实际输出

`shouldThink` 是一个注入函数，默认实现检查用户消息中是否包含 "think" 关键词。这个设计允许上层自定义触发策略。

**消息转换的差异**

Anthropic 的消息结构与 OpenAI 有显著不同：

- 工具调用的结果通过 `NewUserMessage` 发送（Anthropic 规定 tool_result 必须是 user 角色的消息块），而不是像 OpenAI 那样有独立的 tool 角色
- Assistant 消息的内容是 blocks 数组，可以混合文本块和工具调用块
- 图片通过 base64 编码的 `NewImageBlockBase64` 发送，而不是 URL

**流式事件映射**

Anthropic 的流式输出事件类型与 OpenAI 完全不同，但映射到统一事件后对上层透明：

| Anthropic 原生事件 | 映射到 ProviderEvent |
|-------------------|---------------------|
| ContentBlockStartEvent (text) | EventContentStart |
| ContentBlockStartEvent (tool_use) | EventToolUseStart |
| ContentBlockDeltaEvent (thinking_delta) | EventThinkingDelta |
| ContentBlockDeltaEvent (text_delta) | EventContentDelta |
| ContentBlockDeltaEvent (input_json_delta) | EventToolUseDelta |
| ContentBlockStopEvent | EventToolUseStop / EventContentStop |
| MessageStopEvent | EventComplete |

Anthropic 使用 `accumulatedMessage.Accumulate(event)` 来累积流式块，最终在 `MessageStopEvent` 时提供完整的累积结果。

### 5.2 OpenAIClient：基准实现与被复用基础

OpenAI Client 是最标准的实现，约 430 行代码。它的核心价值不仅仅是服务 OpenAI，更作为 Groq、OpenRouter、X.AI、Local 四个厂商的复用基础。

**消息转换**

OpenAI 的消息格式是行业事实标准。用户消息用 `openai.UserMessage(content)`，助手消息用 `openai.ChatCompletionAssistantMessageParam`，工具结果用 `openai.ToolMessage`。图片通过 URL 发送。

**推理模型适配**

OpenAI 的推理模型（O 系列）使用 `MaxCompletionTokens` 而非 `MaxTokens`，并通过 `ReasoningEffort` 控制推理深度：

```go
if o.providerOptions.model.CanReason == true {
    params.MaxCompletionTokens = openai.Int(o.providerOptions.maxTokens)
    params.ReasoningEffort = shared.ReasoningEffortMedium  // 默认
} else {
    params.MaxTokens = openai.Int(o.providerOptions.maxTokens)
}
```

`CanReason` 是 `Model` 结构体上的布尔字段，在模型定义时静态确定。这个分支处理模式后来被 Copilot Client 完全复制。

**流式处理**

OpenAI 使用 `openai.ChatCompletionAccumulator` 累积流式块。每个 chunk 的 `choice.Delta.Content` 直接作为 `EventContentDelta` 发出。工具调用在流结束后从累积器中提取。

### 5.3 GeminiClient：Google 的特有 API 适配

Gemini Client 约 555 行代码，是仅次于 Copilot 的第二长实现。

**Chat 模式 vs Generate 模式**

Gemini Client 使用 `client.Chats.Create` 创建 Chat 会话，然后通过 `chat.SendMessage` 发送消息。这与其他 Provider 直接调用 completion API 不同。Chat 模式的好处是 Google SDK 自动管理会话状态。

关键细节：消息被分为 history（除最后一条外的所有消息）和 lastMsg（最后一条消息）：

```go
history := geminiMessages[:len(geminiMessages)-1]
lastMsg := geminiMessages[len(geminiMessages)-1]
chat, _ := g.client.Chats.Create(ctx, g.providerOptions.model.APIModel, config, history)
resp, err := chat.SendMessage(ctx, lastMsgParts...)
```

系统消息不在消息列表中，而是放在 `GenerateContentConfig.SystemInstruction` 字段。

**Schema 转换**

Gemini 的工具定义需要将 JSON Schema 转换为 `genai.Schema` 类型。这个转换逻辑是最复杂的部分之一，需要递归处理 `object` 和 `array` 类型：

```go
func convertToSchema(param interface{}) *genai.Schema {
    schema := &genai.Schema{Type: genai.TypeString}
    paramMap, ok := param.(map[string]interface{})
    // ...递归处理 properties 和 items
}
```

这是因为 OpenCode 内部的工具参数用 `map[string]interface{}` 表示（与 JSON Schema 兼容），而 Google SDK 需要强类型的 `genai.Schema`。

**工具调用的 ID 问题**

Gemini 的 FunctionCall 不返回 ID 字段，OpenCode 需要自己生成：

```go
id := "call_" + uuid.New().String()
```

而 OpenAI 和 Anthropic 的 API 会在响应中返回工具调用的 ID。这是 Gemini 适配中一个容易被忽略但很重要的差异。

**Tool Result 格式差异**

Gemini 的 FunctionResponse 要求传入工具名称和响应内容，而不是工具调用 ID。OpenCode 需要遍历历史消息找到对应的工具调用名称：

```go
for _, m := range messages {
    if m.Role == message.Assistant {
        for _, call := range m.ToolCalls() {
            if call.ID == result.ToolCallID {
                toolCall = call
                break
            }
        }
    }
}
```

这是一个 O(n^2) 的查找操作，在生产环境中可能有性能影响。

### 5.4 CopilotClient：OAuth 认证与 Monkey Patch

Copilot Client 是最复杂的实现，约 670 行代码。它使用 OpenAI SDK 但需要处理认证流程和 Claude 模型的流式兼容性问题。

**OAuth Token 交换流程**

```mermaid
graph LR
    A[GitHub Token 来源之一] --> B[exchangeGitHubToken]
    B --> C[Bearer Token]
    C --> D[OpenAI Client with Bearer Token]
    D --> E[api.githubcopilot.com]

    subgraph Token 来源
        F1[GITHUB_TOKEN 环境变量]
        F2[配置文件 apiKey]
        F3[GitHub CLI/Copilot 认证文件]
    end

    F1 --> A
    F2 --> A
    F3 --> A
```

GitHub Copilot 的认证是两步过程：
1. 用户提供 GitHub OAuth Token（从环境变量、配置文件或 GitHub CLI 凭据获取）
2. 用 GitHub Token 调用 `https://api.github.com/copilot_internal/v2/token` 交换 Bearer Token
3. 用 Bearer Token 作为 API Key 访问 `https://api.githubcopilot.com`

Bearer Token 有有效期限制，过期后 API 返回 401。Copilot Client 的 `shouldRetry` 在收到 401 时自动重新交换 Token 并重试：

```go
if apierr.StatusCode == 401 {
    newBearerToken, tokenErr := c.exchangeGitHubToken(githubToken)
    if tokenErr == nil {
        c.options.bearerToken = newBearerToken
        return true, 1000, nil  // 1 秒后重试
    }
}
```

**Sonnet-4 多工具调用的 Monkey Patch**

Copilot 的 Claude 模型通过 OpenAI 兼容接口暴露，但在流式工具调用方面行为与原生 OpenAI 不一致。当 Claude Sonnet-4 通过 Copilot API 生成多个工具调用时，流式事件中的 ToolCall 分块可能有异常行为。

OpenCode 通过 `isAnthropicModel()` 检测当前是否是 Anthropic 模型，如果是则手动管理工具调用的累积：

```go
if c.isAnthropicModel() {
    // Monkeypatch adapter for Sonnet-4 multi-tool use
    // 手动跟踪 currentToolCallId，处理增量片段
}
```

这段代码本质上是在 Copilot 的 OpenAI 兼容层之上再做一层适配，补偿 Copilot API 对 Anthropic 模型流式输出转换的不完善之处。

**请求头伪装**

Copilot Client 必须携带特定的请求头才能通过 GitHub 的 API 网关：

```go
option.WithHeader("Editor-Version", "OpenCode/1.0"),
option.WithHeader("Editor-Plugin-Version", "OpenCode/1.0"),
option.WithHeader("Copilot-Integration-Id", "vscode-chat"),
```

`Copilot-Integration-Id: vscode-chat` 是 GitHub Copilot API 识别客户端类型的标识。使用 `vscode-chat` 值意味着 OpenCode 伪装为 VS Code 的 Copilot Chat 扩展。这可能违反 GitHub 的服务条款，但这是让 Copilot API 正常工作的必要条件。

### 5.5 BedrockClient：委托模式

Bedrock Client 是最简单的实现之一，约 100 行代码。它的核心设计是**委托**：Bedrock 不是模型厂商，而是 AWS 的托管服务。底层运行的仍然是 Anthropic 的模型。

```go
type bedrockClient struct {
    providerOptions providerClientOptions
    options         bedrockOptions
    childProvider   ProviderClient  // 委托给 AnthropicClient
}
```

构造函数的关键逻辑：

1. 从环境变量获取 AWS Region
2. 在模型名前添加区域前缀（如 `us.anthropic.claude-3-7-sonnet-20250219-v1:0`）
3. 检测模型名是否包含 "anthropic"，如果是则创建 AnthropicClient 并启用 Bedrock 模式

```go
if strings.Contains(string(opts.model.APIModel), "anthropic") {
    anthropicOpts.anthropicOptions = append(anthropicOpts.anthropicOptions,
        WithAnthropicBedrock(true),
        WithAnthropicDisableCache(),
    )
    return &bedrockClient{childProvider: newAnthropicClient(anthropicOpts)}
}
```

`send` 和 `stream` 方法直接委托给 `childProvider`。如果 `childProvider` 为 nil（不支持的模型），则返回错误。

注意：Bedrock 适配禁用了 Prompt Caching（`WithAnthropicDisableCache()`），因为 AWS Bedrock 的 Anthropic 端点对缓存的支持方式与直接调用 Anthropic API 不同。

## 6. 复用策略分析

12 个路由最终只有 5 个独立 Client 实现。剩余的通过三种复用模式适配。

### 6.1 模式 A：Base URL 替换（4 个厂商零代码复用）

Groq、OpenRouter、X.AI、Local 四个厂商的 API 与 OpenAI 完全兼容，只需要修改 Base URL：

| 厂商 | Base URL | 额外配置 |
|------|---------|----------|
| Groq | `https://api.groq.com/openai/v1` | 无 |
| OpenRouter | `https://openrouter.ai/api/v1` | `HTTP-Referer` 和 `X-Title` 请求头 |
| X.AI | `https://api.x.ai/v1` | 无 |
| Local | `$LOCAL_ENDPOINT` 环境变量 | 无 |

在工厂函数中的实现只需 3-8 行：

```go
case models.ProviderGROQ:
    clientOptions.openaiOptions = append(clientOptions.openaiOptions,
        WithOpenAIBaseURL("https://api.groq.com/openai/v1"))
    return &baseProvider[OpenAIClient]{
        options: clientOptions,
        client:  newOpenAIClient(clientOptions)}, nil
```

OpenRouter 是唯一需要额外请求头的：`HTTP-Referer: opencode.ai` 和 `X-Title: OpenCode`。这是 OpenRouter 的计费和统计要求。

### 6.2 模式 B：结构体嵌入（Azure）

Azure Client 通过嵌入 `openaiClient` 实现，约 47 行代码：

```go
type azureClient struct {
    *openaiClient
}
```

Azure OpenAI 的认证有三种方式（按优先级）：
1. API Key（从配置或 `AZURE_OPENAI_API_KEY` 环境变量）
2. Azure Default Credential（通过 `azidentity.NewDefaultAzureCredential`）
3. 回退到普通 OpenAI Client（如果 endpoint 和 apiVersion 未配置）

Azure 的特殊之处在于使用 `azure.WithEndpoint` 而非 `option.WithBaseURL`。OpenAI Go SDK 原生支持 Azure，提供了 `azure` 子包处理认证和端点配置。

### 6.3 模式 C：后端切换（VertexAI）

VertexAI Client 约 34 行代码，直接复用 GeminiClient：

```go
func newVertexAIClient(opts providerClientOptions) VertexAIClient {
    client, _ := genai.NewClient(context.Background(), &genai.ClientConfig{
        Project:  os.Getenv("VERTEXAI_PROJECT"),
        Location: os.Getenv("VERTEXAI_LOCATION"),
        Backend:  genai.BackendVertexAI,  // 关键差异
    })
    return &geminiClient{providerOptions: opts, client: client}
}
```

Google 的 `genai` SDK 原生支持两种后端：`BackendGeminiAPI`（直连 Google AI Studio）和 `BackendVertexAI`（通过 Google Cloud）。只需配置不同的 Backend、Project 和 Location 参数，SDK 自动处理认证和端点差异。返回的仍然是 `geminiClient` 类型，所有 Gemini 的消息转换、工具转换、流式处理逻辑完全复用。

### 6.4 复用策略总结

```mermaid
graph TB
    subgraph 独立实现
        AC[AnthropicClient ~470 行]
        OC[OpenAIClient ~430 行]
        GC[GeminiClient ~555 行]
        CC[CopilotClient ~670 行]
    end

    subgraph 委托模式
        BC[BedrockClient ~100 行 委托 AnthropicClient]
    end

    subgraph 嵌入模式
        AZC[AzureClient ~47 行 嵌入 OpenAIClient]
    end

    subgraph Base URL 替换
        GQ[Groq 0 行]
        OR[OpenRouter 0 行]
        XA[X.AI 0 行]
        LC[Local 0 行]
    end

    subgraph 后端切换
        VA[VertexAIClient ~34 行 返回 geminiClient]
    end

    BC --> AC
    AZC --> OC
    GQ --> OC
    OR --> OC
    XA --> OC
    LC --> OC
    VA --> GC
```

| 复用模式 | 行数 | 厂商数 | 核心机制 |
|---------|------|--------|---------|
| Base URL 替换 | 0 | 4 | OpenAI SDK 的 base URL 配置 |
| 后端切换 | ~34 | 1 | Google SDK 的 Backend 参数 |
| 结构体嵌入 | ~47 | 1 | Go 嵌入 + OpenAI Azure 包 |
| 委托 | ~100 | 1 | childProvider 字段 |

## 7. 流式响应处理

### 7.1 统一的 goroutine + channel 模式

所有 Client 的 `stream` 方法遵循相同模式：

```go
创建 eventChan (chan ProviderEvent)
启动 goroutine {
    for {
        创建 SDK 流式迭代器
        for 迭代器.Next() {
            解析 chunk
            发送 ProviderEvent 到 eventChan
        }
        检查错误
        如果可重试 -> 继续外层循环
        如果不可重试 -> 发送 Error 事件，关闭 channel
    }
}
返回 eventChan
```

`eventChan` 是无缓冲通道。这意味着发送方（goroutine）会阻塞直到消费方读取事件。这个设计保证了事件的顺序性和背压（backpressure）：如果上层消费慢，LLM SDK 的流式读取也会被阻塞。

### 7.2 流式重试的特殊处理

流式响应的重试比非流式复杂得多，因为需要重新创建整个 HTTP 连接和流式迭代器。非流式只需要重新发送请求，流式则需要在外层再包一个 `for` 循环：

```go
go func() {
    for {  // 重试循环
        attempts++
        stream := createNewStream(params)  // 重新创建

        for stream.Next() {  // 流式迭代
            // 处理 chunk
        }

        if err := stream.Err(); err != nil {
            retry, after, _ := shouldRetry(attempts, err)
            if retry {
                time.Sleep(after)  // 等待退避时间
                continue           // 重新创建流
            }
            // 不可重试，发送 Error 事件
        }
        close(eventChan)
        return
    }
}()
```

重试时已经发送的 `ContentDelta` 事件无法撤回。这意味着上层可能收到部分重复内容。但实际场景中，429（限流）通常发生在请求初期，很少有大量内容已经发出后才被限流的情况。

### 7.3 三种 SDK 的流式 API 差异

| 特性 | OpenAI | Anthropic | Gemini |
|------|--------|-----------|--------|
| 流式 API | `NewStreaming()` | `NewStreaming()` | `SendMessageStream()` |
| 迭代方式 | `stream.Next()` + `stream.Current()` | `stream.Next()` + `stream.Current()` | `range` 迭代器 |
| 累积器 | `ChatCompletionAccumulator` | `Message.Accumulate(event)` | 直接从最后一个 resp 提取 |
| 工具调用提取 | 从累积器提取 | 从累积的 Content blocks 提取 | 从流式 resp.Parts 提取 |

Gemini 的流式 API 最特殊：它返回一个可以直接 `range` 的迭代器，同时在每个 resp 中包含完整的当前状态（而不是增量 delta）。这意味着 Gemini 的工具调用在流式过程中就能检测到（不需要等流结束），但也导致了需要用 `isNew` 标记去重的问题。

## 8. 错误处理与重试

### 8.1 统一重试骨架

所有 Client 都实现了 `shouldRetry(attempts int, err error) (bool, int64, error)` 方法，返回三元组：是否重试、等待毫秒数、原始错误。

重试条件因厂商而异：

| Client | 重试的 HTTP 状态码 | 特殊处理 |
|--------|-------------------|---------|
| OpenAI | 429, 500 | 无 |
| Anthropic | 429, 529 | 529 是 Anthropic 特有的过载码 |
| Gemini | 字符串匹配 rate limit/quota | 没有 SDK 错误类型可用 |
| Copilot | 429, 500 + 401 自动刷新 Token | Token 刷新 |

### 8.2 指数退避 + 抖动

```go
backoffMs := 2000 * (1 << (attempts - 1))  // 指数退避
jitterMs := int(float64(backoffMs) * 0.2)  // 20% 抖动
retryMs := backoffMs + jitterMs
```

退避时序（不考虑服务端 Retry-After 头）：

| 尝试 | 退避基数 | 抖动范围 | 总等待 |
|------|---------|---------|--------|
| 1 | 2000ms | 400ms | ~2400ms |
| 2 | 4000ms | 800ms | ~4800ms |
| 3 | 8000ms | 1600ms | ~9600ms |
| 4 | 16000ms | 3200ms | ~19200ms |
| 5 | 32000ms | 6400ms | ~38400ms |
| 6 | 64000ms | 12800ms | ~76800ms |
| 7 | 128000ms | 25600ms | ~153600ms |
| 8 | 256000ms | 51200ms | ~307200ms |

最大 8 次重试（`maxRetries = 8`），总计最长等待约 10 分钟。如果服务端返回 `Retry-After` 头部，优先使用该值而非计算值。

### 8.3 Copilot 的 Token 自动刷新

Copilot 的 `shouldRetry` 在收到 401 时尝试自动刷新 Bearer Token。刷新成功后返回 `(true, 1000, nil)`，即 1 秒后重试。刷新失败则直接返回认证错误。

这个机制对用户完全透明，但有一个隐患：刷新后的新 Token 只更新了 `c.options.bearerToken` 字段，而底层的 OpenAI Client 仍然使用旧 Token 创建。因为 OpenAI Go SDK 的 Client 是不可变的，所以新 Token 实际上不会生效 -- 除非创建新的 Client 实例。代码注释中也承认了这一点（"simplified approach"）。

### 8.4 Gemini 的脆弱错误检测

Gemini Client 的重试判断通过字符串匹配：

```go
if contains(errMsg, "rate limit", "quota exceeded", "too many requests") {
    isRateLimit = true
}
```

这不如检查 HTTP 状态码可靠。原因在于 Google 的 `genai` SDK 没有暴露结构化的错误类型（不像 OpenAI 的 `openai.Error`），只能从错误消息中推断。如果 Google 修改了错误消息的措辞，这个检测就会失效。

## 9. 模型定义系统

### 9.1 模块化注册

模型定义按厂商分文件组织，通过 `init()` 中的 `maps.Copy` 合并到全局 `SupportedModels` 映射：

```go
func init() {
    maps.Copy(SupportedModels, AnthropicModels)
    maps.Copy(SupportedModels, OpenAIModels)
    maps.Copy(SupportedModels, GeminiModels)
    // ... 其他厂商
}
```

这种模式的优点是新增厂商只需要创建新文件、定义模型 map、在 `init()` 中添加一行。缺点是 `init()` 的执行顺序依赖 Go 的文件名排序规则，且全局可变状态不利于测试。

### 9.2 Model 结构体

```go
type Model struct {
    ID                  ModelID
    Name                string
    Provider            ModelProvider
    APIModel            string
    CostPer1MIn         float64
    CostPer1MOut        float64
    CostPer1MInCached   float64
    CostPer1MOutCached  float64
    ContextWindow       int64
    DefaultMaxTokens    int64
    CanReason           bool
    SupportsAttachments bool
}
```

`ID` 是 OpenCode 内部的模型标识（如 `copilot.gpt-4o`），`APIModel` 是发送给 API 的模型名（如 `gpt-4o`）。两者分离是因为不同厂商可能用相同的 API 模型名但需要不同的 OpenCode 内部标识。

`CanReason` 字段影响 Client 的行为：为 true 时使用 `MaxCompletionTokens`（OpenAI）或启用 Thinking（Anthropic），为 false 时使用 `MaxTokens`。

Copilot 的所有模型价格设为 0，因为费用包含在 GitHub Copilot 订阅中。这意味着 Copilot 的成本追踪始终显示 $0。

### 9.3 厂商优先级排序

`ProviderPopularity` 映射定义了厂商的显示排序：

```go
var ProviderPopularity = map[ModelProvider]int{
    ProviderCopilot:    1,
    ProviderAnthropic:  2,
    ProviderOpenAI:     3,
    ProviderGemini:     4,
    // ...
}
```

Copilot 排第一是因为 OpenCode 定位为开源编码工具，Copilot 的用户基数最大。

## 10. 设计精妙之处

### 10.1 泛型组合消除了样板代码

`baseProvider[C ProviderClient]` + 类型别名是最核心的设计。它用一份 `SendMessages`、`StreamResponse`、`Model` 实现，同时为 7 个 Client 提供了不同的具体类型实例化。编译器做代码生成，开发者只维护一份代码。

### 10.2 厂商差异的三层隔离

厂商差异被隔离在三个层面：
- **初始化层面**：`NewProvider` 工厂函数根据厂商名路由到不同的构造函数
- **消息转换层面**：每个 Client 的 `convertMessages` 和 `convertTools` 处理格式差异
- **流式事件层面**：每个 Client 的 `stream` 将厂商特有事件映射为统一 `ProviderEvent`

上层 Agent 代码完全不涉及任何厂商特有的逻辑。

### 10.3 OpenAI 兼容标准的充分利用

OpenAI 的 Chat Completion API 已成为行业事实标准。OpenCode 利用这一点，让 4 个 OpenAI 兼容厂商零代码适配。这比写 4 个独立的 Client 实现节省了约 1600 行代码。

### 10.4 Functional Options 的分层设计

配置系统分两层：
- 外层 `ProviderClientOption`：通用配置（API Key、Model、MaxTokens）
- 内层厂商专属 Option：`AnthropicOption`、`OpenAIOption`、`GeminiOption` 等

外层选项在 `NewProvider` 中应用到 `providerClientOptions`，内层选项在各自的 Client 构造函数中提取。这种分层避免了每个 Client 都需要处理所有配置项。

## 11. 设计局限

1. **Mock Provider 未完成**。`ProviderMock` 分支直接 `panic("not implemented")`，无法用于单元测试。上层 Agent 代码的测试只能通过接口 mock 来实现，无法使用真实的 Provider 调用链路。

2. **Gemini 错误检测脆弱**。通过错误消息字符串匹配判断限流，不如 HTTP 状态码可靠。Google SDK 不暴露结构化错误类型是根本原因。

3. **Copilot Token 刷新不完整**。`shouldRetry` 中更新了 `c.options.bearerToken` 但没有重建 OpenAI Client。SDK Client 是不可变的，刷新后的 Token 不会实际生效。

4. **Gemini Tool Result 查找效率低**。通过 O(n^2) 遍历历史消息来匹配 ToolCallID 和工具名称。消息量大时有性能影响，应该建立索引映射。

5. **providerClientOptions 的耦合**。所有厂商的选项字段集中在一个结构体中，即使某个实例只会用其中一个。随着厂商增多，这个结构体会持续膨胀。

6. **事件语义不完全一致**。`ContentStart` 和 `ContentStop` 只有 Gemini 发出，OpenAI 和 Anthropic 从不发送。上层消费者需要处理这些事件"可能不存在"的情况，增加了消费方的复杂度。

7. **流式重试的重复内容问题**。流式中途触发重试时，已发出的 `ContentDelta` 事件无法撤回。上层可能收到部分重复内容，需要在消费端做去重处理。

8. **模型 ID 命名有 typo**。`CopilotGTP35Turbo` 中 GTP 应为 GPT，这个 typo 已成为代码的一部分。
