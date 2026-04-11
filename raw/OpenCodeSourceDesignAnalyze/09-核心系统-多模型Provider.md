# 09 - 核心系统：多模型 Provider 架构

OpenCode 的多模型 Provider 系统是其核心竞争力的体现。它通过精心设计的抽象层，将 9 个 LLM 厂商（OpenAI、Anthropic、Google、GitHub Copilot、AWS Bedrock、Azure、VertexAI、Groq、X.AI）统一到一个接口之下，同时保留了各厂商的独特能力。

## 1. Provider 抽象接口设计

### 1.1 核心接口

```go
// /internal/llm/provider/provider.go

type Provider interface {
    // 非流式：发送消息，等待完整响应
    SendMessages(ctx context.Context, messages []message.Message, tools []tools.BaseTool) (*ProviderResponse, error)

    // 流式：返回事件通道，逐块接收响应
    StreamResponse(ctx context.Context, messages []message.Message, tools []tools.BaseTool) <-chan ProviderEvent

    // 模型元信息
    Model() models.Model
}
```

**设计洞察**：两个核心方法 `SendMessages` 和 `StreamResponse` 对应 LLM 交互的两种基本模式。所有 9 个 Provider 实现都必须提供这两种模式。

### 1.2 统一事件流

不同厂商的流式响应格式千差万别，OpenCode 将其标准化为一组事件类型：

```go
type EventType string

const (
    EventContentStart  EventType = "content_start"    // 内容生成开始
    EventContentDelta  EventType = "content_delta"    // 内容增量
    EventContentStop   EventType = "content_stop"     // 内容生成结束
    EventThinkingDelta EventType = "thinking_delta"   // 推理过程（Anthropic）
    EventToolUseStart  EventType = "tool_use_start"   // 工具调用开始
    EventToolUseDelta  EventType = "tool_use_delta"   // 工具调用增量
    EventToolUseStop   EventType = "tool_use_stop"    // 工具调用结束
    EventComplete      EventType = "complete"         // 全部完成
    EventError         EventType = "error"            // 错误
    EventWarning       EventType = "warning"          // 警告
)

type ProviderEvent struct {
    Type     EventType
    Content  string
    Thinking string           // 推理链内容
    Response *ProviderResponse
    ToolCall *message.ToolCall
    Error    error
}
```

**精妙之处**：事件类型覆盖了 LLM 流式输出的**完整生命周期**：
- `ContentStart` → `ContentDelta` × N → `ContentStop`：普通文本
- `ThinkingDelta` × N：推理模型（如 Claude Thinking）
- `ToolUseStart` → `ToolUseDelta` × N → `ToolUseStop`：工具调用
- `Complete` / `Error`：终止事件

### 1.3 统一响应格式

```go
type ProviderResponse struct {
    Content      string          // 文本内容
    ToolCalls    []message.ToolCall  // 工具调用列表
    Usage        TokenUsage      // Token 使用统计
    FinishReason message.FinishReason  // 结束原因
}

type TokenUsage struct {
    InputTokens         int64   // 输入 token
    OutputTokens        int64   // 输出 token
    CacheCreationTokens int64   // 缓存创建 token
    CacheReadTokens     int64   // 缓存读取 token
}
```

所有 Provider 返回统一的 `ProviderResponse`，上层 Agent 代码无需关心底层差异。

## 2. 泛型基座 Provider

### 2.1 baseProvider 设计

```go
// /internal/llm/provider/provider.go

type baseProvider[C ProviderClient] struct {
    options providerClientOptions
    client  C
}

func (p *baseProvider[C]) SendMessages(ctx context.Context, messages []message.Message, tools []tools.BaseTool) (*ProviderResponse, error) {
    messages = p.cleanMessages(messages)  // 清理空消息
    return p.client.send(ctx, messages, tools)
}

func (p *baseProvider[C]) StreamResponse(ctx context.Context, messages []message.Message, tools []tools.BaseTool) <-chan ProviderEvent {
    messages = p.cleanMessages(messages)
    return p.client.stream(ctx, messages, tools)
}

func (p *baseProvider[C]) Model() models.Model {
    return p.options.model
}
```

**设计评价**：`baseProvider` 是一个精巧的**泛型外壳**。它：
1. 提供了公共的 `Model()` 实现（所有 Provider 相同）
2. 提供了公共的消息清理逻辑
3. 委托给泛型参数 `C`（具体客户端）处理协议差异

这意味着 9 个 Provider 类型只需定义类型别名 + 创建函数，不需要重复实现公共方法：

```go
// 各 Provider 类型的定义极其轻量
type OpenAIClient   ProviderClient
type AnthropicClient ProviderClient
type GeminiClient   ProviderClient
type CopilotClient  ProviderClient
type BedrockClient   ProviderClient
type AzureClient    ProviderClient
type VertexAIClient ProviderClient
```

### 2.2 Provider 工厂

```go
func NewProvider(providerName models.ModelProvider, opts ...ProviderClientOption) (Provider, error) {
    clientOptions := providerClientOptions{}
    for _, o := range opts {
        o(&clientOptions)
    }

    switch providerName {
    case models.ProviderOpenAI:
        return &baseProvider[OpenAIClient]{
            options: clientOptions,
            client:  newOpenAIClient(clientOptions),
        }, nil
    case models.ProviderAnthropic:
        return &baseProvider[AnthropicClient]{
            options: clientOptions,
            client:  newAnthropicClient(clientOptions),
        }, nil
    // ... 其他 Provider
    }
}
```

## 3. Provider 路由与复用策略

### 3.1 9 个 Provider，6 个实现

OpenCode 没有为每个 Provider 都写独立实现，而是巧妙地复用了基础实现：

```
实际实现数量 < Provider 数量，通过复用实现
```

```mermaid
graph LR
    OpenAI[openaiClient<br/>~450 行] --> Groq[Groq = OpenAI + base URL]
    OpenAI --> OpenRouter[OpenRouter = OpenAI + base URL + headers]
    OpenAI --> XAI[X.AI = OpenAI + base URL]
    OpenAI --> Local[Local = OpenAI + LOCAL_ENDPOINT]
    OpenAI --> Copilot[copilotClient<br/>~550 行<br/>OpenAI fork + 认证]

    Anthropic[anthropicClient<br/>~380 行] --> Bedrock[Bedrock = Anthropic over AWS]

    Gemini[geminiClient<br/>~350 行] --> VertexAI[VertexAI = Gemini + cloud config]

    Azure[AzureClient<br/>~30 行] --> AzureOpenAI[Azure OpenAI wrapper]
```

### 3.2 复用模式详解

**模式 A: Base URL 替换**（Groq、OpenRouter、X.AI、Local）

```go
// /internal/llm/provider/provider.go

case models.ProviderGROQ:
    clientOptions.openaiOptions = append(clientOptions.openaiOptions,
        WithOpenAIBaseURL("https://api.groq.com/openai/v1"),
    )
    return &baseProvider[OpenAIClient]{
        options: clientOptions,
        client:  newOpenAIClient(clientOptions),
    }, nil

case models.ProviderOpenRouter:
    clientOptions.openaiOptions = append(clientOptions.openaiOptions,
        WithOpenAIBaseURL("https://openrouter.ai/api/v1"),
        WithOpenAIExtraHeaders(map[string]string{
            "HTTP-Referer": "opencode.ai",
            "X-Title":      "OpenCode",
        }),
    )
    return &baseProvider[OpenAIClient]{...}, nil

case models.ProviderXAI:
    clientOptions.openaiOptions = append(clientOptions.openaiOptions,
        WithOpenAIBaseURL("https://api.x.ai/v1"),
    )
    return &baseProvider[OpenAIClient]{...}, nil
```

**设计洞察**：这些厂商的 API 与 OpenAI 完全兼容（OpenAI-compatible），只需要修改 Base URL。这是一种"零代码增量"的适配策略 —— 新增一个兼容厂商只需要 3 行代码。

**模式 B: 子 Provider 委托**（Bedrock）

```go
// /internal/llm/provider/bedrock.go

type bedrockClient struct {
    providerOptions providerClientOptions
    options         bedrockOptions
    childProvider   ProviderClient  // 委托给 Anthropic Client
}

func newBedrockClient(opts providerClientOptions) BedrockClient {
    // ...
    if strings.Contains(string(opts.model.APIModel), "anthropic") {
        // AWS Bedrock 的 Claude 模型实际使用 Anthropic SDK
        anthropicOpts := opts
        anthropicOpts.anthropicOptions = append(anthropicOpts.anthropicOptions,
            WithAnthropicBedrock(true),
            WithAnthropicDisableCache(),
        )
        return &bedrockClient{
            providerOptions: opts,
            childProvider:   newAnthropicClient(anthropicOpts),
        }
    }
}

func (b *bedrockClient) send(ctx context.Context, messages []message.Message, tools []tools.BaseTool) (*ProviderResponse, error) {
    if b.childProvider == nil {
        return nil, errors.New("unsupported model for bedrock provider")
    }
    return b.childProvider.send(ctx, messages, tools)
}
```

**设计洞察**：Bedrock 本身不是模型厂商，而是 AWS 的托管服务，底层运行的仍然是 Anthropic 的模型。所以 Bedrock Client 只是一个"区域前缀 + 委托"的薄包装层。

**模式 C: 后端切换**（VertexAI）

```go
// /internal/llm/provider/vertexai.go

func newVertexAIClient(opts providerClientOptions) VertexAIClient {
    client, err := genai.NewClient(context.Background(), &genai.ClientConfig{
        Project:  os.Getenv("VERTEXAI_PROJECT"),
        Location: os.Getenv("VERTEXAI_LOCATION"),
        Backend:  genai.BackendVertexAI,  // ← 关键：切换后端
    })
    return &geminiClient{
        providerOptions: opts,
        client:          client,
    }
}
```

Google 的 `genai` SDK 本身就支持两种后端（Gemini API 和 VertexAI），只需要配置不同的 `Backend`。

## 4. 各 Provider 实现的适配差异

### 4.1 消息转换

每个 Provider 都需要将 OpenCode 内部的 `message.Message` 转换为自己的 API 格式：

```mermaid
graph LR
    A[message.Message<br/>内部统一格式] --> B{Provider 类型}
    B --> C[openai.ChatCompletionMessageParamUnion]
    B --> D[anthropic.MessageParam]
    B --> E[genai.Content]

    C --> F[OpenAI API]
    D --> G[Anthropic API]
    E --> H[Google Gemini API]
```

**OpenAI 适配**（标准）：

```go
func (o *openaiClient) convertMessages(messages []message.Message) []openai.ChatCompletionMessageParamUnion {
    openaiMessages = append(openaiMessages, openai.SystemMessage(o.providerOptions.systemMessage))
    for _, msg := range messages {
        switch msg.Role {
        case message.User:
            content := []openai.ChatCompletionContentPartUnionParam{
                openai.ChatCompletionContentPartTextParam{Text: msg.Content().String()},
            }
            openaiMessages = append(openaiMessages, openai.UserMessage(content))
        case message.Assistant:
            assistantMsg := openai.ChatCompletionAssistantMessageParam{Role: "assistant"}
            if len(msg.ToolCalls()) > 0 {
                assistantMsg.ToolCalls = make([]openai.ChatCompletionMessageToolCallParam, len(msg.ToolCalls()))
                for i, call := range msg.ToolCalls() {
                    assistantMsg.ToolCalls[i] = openai.ChatCompletionMessageToolCallParam{
                        ID: call.ID, Type: "function",
                        Function: openai.ChatCompletionMessageToolCallFunctionParam{
                            Name: call.Name, Arguments: call.Input,
                        },
                    }
                }
            }
            openaiMessages = append(openaiMessages, openai.ChatCompletionMessageParamUnion{OfAssistant: &assistantMsg})
        case message.Tool:
            for _, result := range msg.ToolResults() {
                openaiMessages = append(openaiMessages, openai.ToolMessage(result.Content, result.ToolCallID))
            }
        }
    }
    return openaiMessages
}
```

**Anthropic 适配**（含 Prompt Caching）：

```go
func (a *anthropicClient) convertMessages(messages []message.Message) []anthropic.MessageParam {
    for i, msg := range messages {
        cache := false
        if i > len(messages)-3 {
            cache = true  // 最近 3 条消息启用缓存
        }
        switch msg.Role {
        case message.User:
            content := anthropic.NewTextBlock(msg.Content().String())
            if cache && !a.options.disableCache {
                content.OfText.CacheControl = anthropic.CacheControlEphemeralParam{Type: "ephemeral"}
            }
            // ...
        }
    }
}
```

**设计洞察**：Anthropic 适配中最重要的设计是 **Prompt Caching**。自动为最近 3 条消息添加 `ephemeral` 缓存控制标记，系统消息也始终缓存。这显著降低了重复对话的成本。

### 4.2 工具转换

```mermaid
graph TB
    subgraph "OpenCode 工具"
        BT[tools.BaseTool]
        TI[ToolInfo: Name, Description, Parameters, Required]
    end

    subgraph "适配层"
        OT[openai.ChatCompletionToolParam]
        AT[anthropic.ToolUnionParam]
        GT[genai.Tool]
    end

    BT --> TI
    TI --> OT
    TI --> AT
    TI --> GT
```

**Anthropic 工具定义也支持缓存**：

```go
func (a *anthropicClient) convertTools(tools []toolsPkg.BaseTool) []anthropic.ToolUnionParam {
    for i, tool := range tools {
        toolParam := anthropic.ToolParam{
            Name: info.Name,
            Description: anthropic.String(info.Description),
            InputSchema: anthropic.ToolInputSchemaParam{Properties: info.Parameters},
        }
        // 最后一个工具添加缓存标记（Anthropic 要求缓存是连续的）
        if i == len(tools)-1 && !a.options.disableCache {
            toolParam.CacheControl = anthropic.CacheControlEphemeralParam{Type: "ephemeral"}
        }
        anthropicTools[i] = anthropic.ToolUnionParam{OfTool: &toolParam}
    }
    return anthropicTools
}
```

**设计洞察**：Anthropic 的缓存要求工具定义中只有最后一个可以有 `CacheControl`。这是一个约束条件，OpenCode 通过 `i == len(tools)-1` 巧妙地满足了它。

### 4.3 Thinking/推理模式

Anthropic Claude 的 Thinking 模式需要特殊处理：

```go
// /internal/llm/provider/anthropic.go

func (a *anthropicClient) preparedMessages(messages []anthropic.MessageParam, tools []anthropic.ToolUnionParam) anthropic.MessageNewParams {
    var thinkingParam anthropic.ThinkingConfigParamUnion
    lastMessage := messages[len(messages)-1]
    isUser := lastMessage.Role == anthropic.MessageParamRoleUser
    messageContent := ""
    temperature := anthropic.Float(0)

    if isUser {
        // 提取用户消息内容
        for _, m := range lastMessage.Content {
            if m.OfText != nil && m.OfText.Text != "" {
                messageContent = m.OfText.Text
            }
        }
        // 根据 shouldThink 函数决定是否启用 Thinking
        if messageContent != "" && a.options.shouldThink != nil && a.options.shouldThink(messageContent) {
            thinkingParam = anthropic.ThinkingConfigParamOfEnabled(
                int64(float64(a.providerOptions.maxTokens) * 0.8),  // 预留 80% 给 thinking
            )
            temperature = anthropic.Float(1)  // Thinking 时必须温度=1
        }
    }

    return anthropic.MessageNewParams{
        Thinking: thinkingParam,
        Temperature: temperature,
        // ...
    }
}
```

默认的 `shouldThink` 函数检查用户消息中是否包含 "think" 关键词：

```go
func DefaultShouldThinkFn(s string) bool {
    return strings.Contains(strings.ToLower(s), "think")
}
```

**设计评价**：这是一种**基于关键词触发的推理模式**，简单实用但不够智能。更好的方案可能是让 Agent 自主决定是否启用推理。

## 5. 流式响应处理模式

### 5.1 OpenAI 流式

```go
func (o *openaiClient) stream(ctx context.Context, ...) <-chan ProviderEvent {
    eventChan := make(chan ProviderEvent)
    go func() {
        openaiStream := o.client.Chat.Completions.NewStreaming(ctx, params)
        acc := openai.ChatCompletionAccumulator{}

        for openaiStream.Next() {
            chunk := openaiStream.Current()
            acc.AddChunk(chunk)
            for _, choice := range chunk.Choices {
                if choice.Delta.Content != "" {
                    eventChan <- ProviderEvent{Type: EventContentDelta, Content: choice.Delta.Content}
                }
            }
        }
        // 完成时发送 Complete 事件
        eventChan <- ProviderEvent{Type: EventComplete, Response: &ProviderResponse{...}}
        close(eventChan)
    }()
    return eventChan
}
```

### 5.2 Anthropic 流式（最复杂）

Anthropic 的流式响应需要处理最多的事件类型：

```go
for anthropicStream.Next() {
    event := anthropicStream.Current()
    accumulatedMessage.Accumulate(event)

    switch event := event.AsAny().(type) {
    case anthropic.ContentBlockStartEvent:
        if event.ContentBlock.Type == "text" {
            eventChan <- ProviderEvent{Type: EventContentStart}
        } else if event.ContentBlock.Type == "tool_use" {
            eventChan <- ProviderEvent{Type: EventToolUseStart, ToolCall: &message.ToolCall{...}}
        }
    case anthropic.ContentBlockDeltaEvent:
        if event.Delta.Type == "thinking_delta" {
            eventChan <- ProviderEvent{Type: EventThinkingDelta, Thinking: event.Delta.Thinking}
        } else if event.Delta.Type == "text_delta" {
            eventChan <- ProviderEvent{Type: EventContentDelta, Content: event.Delta.Text}
        } else if event.Delta.Type == "input_json_delta" {
            eventChan <- ProviderEvent{Type: EventToolUseDelta, ToolCall: &message.ToolCall{
                Input: event.Delta.JSON.PartialJSON.Raw(),
            }}
        }
    case anthropic.ContentBlockStopEvent:
        eventChan <- ProviderEvent{Type: EventToolUseStop}  // 或 EventContentStop
    case anthropic.MessageStopEvent:
        eventChan <- ProviderEvent{Type: EventComplete, Response: &ProviderResponse{...}}
    }
}
```

### 5.3 Copilot 流式（含 Monkey Patch）

GitHub Copilot 的 Claude 模型（Sonnet-4）存在 tool repetition 问题，OpenCode 加入了 monkey patch：

```go
// /internal/llm/provider/copilot.go

if c.isAnthropicModel() {
    // Monkeypatch adapter for Sonnet-4 multi-tool use
    for _, choice := range chunk.Choices {
        if choice.Delta.ToolCalls != nil && len(choice.Delta.ToolCalls) > 0 {
            toolCall := choice.Delta.ToolCalls[0]
            if currentToolCallId == "" {
                // 检测到新的 tool use
                currentToolCallId = toolCall.ID
                currentToolCall = openai.ChatCompletionMessageToolCall{...}
            } else {
                if toolCall.ID == "" {
                    // 同一 tool 的增量数据
                    currentToolCall.Function.Arguments += toolCall.Function.Arguments
                } else {
                    // 新的 tool use
                    msgToolCalls = append(msgToolCalls, currentToolCall)
                    currentToolCallId = toolCall.ID
                    currentToolCall = openai.ChatCompletionMessageToolCall{...}
                }
            }
        }
    }
}
```

**设计评价**：这是典型的"生产环境修补"。Copilot API 虽然使用 OpenAI 兼容格式，但 Claude 模型的 stream 行为与 OpenAI 不完全一致。OpenCode 选择了运行时适配而非修改上游 SDK，这是一个务实的选择。

## 6. 错误处理与重试机制

### 6.1 统一重试策略

所有 Provider 都实现了相同的重试逻辑：

```go
func (o *openaiClient) shouldRetry(attempts int, err error) (bool, int64, error) {
    var apierr *openai.Error
    if !errors.As(err, &apierr) {
        return false, 0, err
    }

    // 只对 429 和 500 重试
    if apierr.StatusCode != 429 && apierr.StatusCode != 500 {
        return false, 0, err
    }

    if attempts > maxRetries {  // maxRetries = 8
        return false, 0, fmt.Errorf("maximum retry attempts reached: %d retries", maxRetries)
    }

    // 指数退避 + 抖动
    backoffMs := 2000 * (1 << (attempts - 1))
    jitterMs := int(float64(backoffMs) * 0.2)
    retryMs := backoffMs + jitterMs

    // 优先使用 Retry-After 头部
    if retryAfterValues := apierr.Response.Header.Values("Retry-After"); len(retryAfterValues) > 0 {
        if _, err := fmt.Sscanf(retryAfterValues[0], "%d", &retryMs); err == nil {
            retryMs = retryMs * 1000
        }
    }
    return true, int64(retryMs), nil
}
```

**重试时序**：

```
Attempt 1: 立即
Attempt 2: ~2.4s  (2000ms * 2^1 + 20% jitter)
Attempt 3: ~4.8s  (2000ms * 2^2 + 20% jitter)
Attempt 4: ~9.6s
Attempt 5: ~19.2s
Attempt 6: ~38.4s
Attempt 7: ~76.8s
Attempt 8: ~153.6s
```

### 6.2 流式重试

流式响应的重试更加复杂 —— 需要重新创建整个流：

```go
go func() {
    for {
        attempts++
        stream := o.client.Chat.Completions.NewStreaming(ctx, params)
        // 处理流...

        if err := stream.Err(); err != nil {
            retry, after, retryErr := o.shouldRetry(attempts, err)
            if retry {
                select {
                case <-ctx.Done():
                    close(eventChan); return
                case <-time.After(time.Duration(after) * time.Millisecond):
                    continue  // 重新创建流并尝试
                }
            }
            eventChan <- ProviderEvent{Type: EventError, Error: retryErr}
            close(eventChan); return
        }
        close(eventChan); return
    }
}()
```

### 6.3 Copilot 特殊处理：Token 刷新

Copilot Provider 额外处理了 401 认证失败（token 过期）：

```go
func (c *copilotClient) shouldRetry(attempts int, err error) (bool, int64, error) {
    var apierr *openai.Error
    if apierr.StatusCode == 401 {
        // 尝试刷新 Bearer Token
        githubToken := os.Getenv("GITHUB_TOKEN")
        if githubToken == "" { githubToken = c.providerOptions.apiKey }
        if githubToken == "" { githubToken, _ = config.LoadGitHubToken() }

        if githubToken != "" {
            newBearerToken, tokenErr := c.exchangeGitHubToken(githubToken)
            if tokenErr == nil {
                c.options.bearerToken = newBearerToken
                logging.Info("Refreshed Copilot bearer token")
                return true, 1000, nil  // 1 秒后重试
            }
        }
        return false, 0, fmt.Errorf("authentication failed: %w", err)
    }
    // 常规 429/500 重试...
}
```

**设计洞察**：GitHub Copilot 的 Bearer Token 有有效期限制，过期后需要用 GitHub OAuth Token 重新交换。这个自动刷新机制对用户完全透明。

## 7. Token 计算与上下文管理

### 7.1 统一 Token Usage

```go
type TokenUsage struct {
    InputTokens         int64  // 实际输入 token
    OutputTokens        int64  // 生成 token
    CacheCreationTokens int64  // 写入缓存的 token
    CacheReadTokens     int64  // 从缓存读取的 token
}
```

### 7.2 各 Provider 的 Token 统计差异

| Provider | CacheCreation | CacheRead | 获取方式 |
|----------|--------------|-----------|----------|
| OpenAI | 不提供 | `CachedTokens` | `PromptTokensDetails.CachedTokens` |
| Anthropic | 直接提供 | 直接提供 | `CacheCreationInputTokens` / `CacheReadInputTokens` |
| Gemini | 不直接提供 | 提供 | `CachedContentTokenCount` |
| Copilot | 不提供 | `CachedTokens` | 与 OpenAI 相同 |

OpenAI 适配的 Token 计算：

```go
func (o *openaiClient) usage(completion openai.ChatCompletion) TokenUsage {
    cachedTokens := completion.Usage.PromptTokensDetails.CachedTokens
    inputTokens := completion.Usage.PromptTokens - cachedTokens  // 减去缓存 = 实际输入
    return TokenUsage{
        InputTokens:         inputTokens,
        OutputTokens:        completion.Usage.CompletionTokens,
        CacheCreationTokens: 0,  // OpenAI 不区分创建/读取
        CacheReadTokens:     cachedTokens,
    }
}
```

### 7.3 成本计算

```go
// /internal/llm/agent/agent.go - TrackUsage

func (a *agent) TrackUsage(ctx context.Context, sessionID string, model models.Model, usage provider.TokenUsage) error {
    cost := model.CostPer1MInCached/1e6*float64(usage.CacheCreationTokens) +
            model.CostPer1MOutCached/1e6*float64(usage.CacheReadTokens) +
            model.CostPer1MIn/1e6*float64(usage.InputTokens) +
            model.CostPer1MOut/1e6*float64(usage.OutputTokens)

    sess.Cost += cost
    sess.CompletionTokens = usage.OutputTokens + usage.CacheReadTokens
    sess.PromptTokens = usage.InputTokens + usage.CacheCreationTokens
}
```

**设计洞察**：成本计算考虑了 4 种 Token 类型，每种有不同的单价。缓存读取通常比重新计算便宜得多（Anthropic 缓存读取价格是输入的 10%）。

## 8. 模型定义系统

### 8.1 模块化模型注册

模型定义按 Provider 分文件组织，通过 `init()` 函数合并到全局映射：

```go
// /internal/llm/models/models.go

var SupportedModels = map[ModelID]Model{}

func init() {
    maps.Copy(SupportedModels, AnthropicModels)
    maps.Copy(SupportedModels, OpenAIModels)
    maps.Copy(SupportedModels, GeminiModels)
    maps.Copy(SupportedModels, GroqModels)
    maps.Copy(SupportedModels, AzureModels)
    maps.Copy(SupportedModels, OpenRouterModels)
    maps.Copy(SupportedModels, XAIModels)
    maps.Copy(SupportedModels, VertexAIGeminiModels)
    maps.Copy(SupportedModels, CopilotModels)
}
```

### 8.2 模型元数据结构

```go
type Model struct {
    ID                  ModelID       // 内部 ID（如 "copilot.gpt-4o"）
    Name                string        // 显示名称
    Provider            ModelProvider // 所属 Provider
    APIModel            string        // API 调用时的模型名
    CostPer1MIn         float64       // 每百万输入 token 价格
    CostPer1MOut        float64       // 每百万输出 token 价格
    CostPer1MInCached   float64       // 缓存输入价格
    CostPer1MOutCached  float64       // 缓存输出价格
    ContextWindow       int64         // 上下文窗口大小
    DefaultMaxTokens    int64         // 默认最大输出
    CanReason           bool          // 是否支持推理
    SupportsAttachments bool          // 是否支持附件（图片等）
}
```

**Copilot 模型的特殊性**：成本全部设为 0，因为费用包含在 GitHub Copilot 订阅中。

## 9. 各 Provider 实现的复杂度对比

```mermaid
gantt
    title 代码行数对比（估算）
    dateFormat  X
    axisFormat %s

    section 核心文件
    copilot.go   :0, 550
    anthropic.go :0, 380
    openai.go    :0, 360
    gemini.go    :0, 350
    provider.go  :0, 180

    section 薄适配层
    azure.go     :0, 30
    vertexai.go  :0, 25
    bedrock.go   :0, 70
```

| Provider | 行数 | 复杂度 | 策略 |
|----------|------|--------|------|
| **Copilot** | ~550 | 高 | OpenAI SDK + 认证流程 + Monkey Patch |
| **Anthropic** | ~380 | 高 | 原生 SDK + Thinking + Prompt Caching |
| **OpenAI** | ~360 | 中 | 原生 SDK（基准实现） |
| **Gemini** | ~350 | 中 | Google SDK + Schema 转换 |
| **Bedrock** | ~70 | 低 | 委托给 Anthropic Client |
| **Azure** | ~30 | 低 | OpenAI Azure 包装 |
| **VertexAI** | ~25 | 低 | Gemini 后端切换 |
| **Groq** | 0 | 零 | OpenAI + Base URL |
| **OpenRouter** | 0 | 零 | OpenAI + Base URL + Headers |
| **X.AI** | 0 | 零 | OpenAI + Base URL |

## 10. 精妙设计总结

### 10.1 泛型外壳模式

`baseProvider[C ProviderClient]` 是最核心的设计模式。它让所有 Provider 共享公共行为（消息清理、Model 返回），同时将协议差异下沉到具体的 Client 实现中。这比传统的接口 + 实现模式更简洁。

### 10.2 零代码新增 Provider

对于 OpenAI 兼容的 Provider，新增只需要 3 行：

```go
case models.ProviderNewVendor:
    clientOptions.openaiOptions = append(clientOptions.openaiOptions,
        WithOpenAIBaseURL("https://api.vendor.com/v1"))
    return &baseProvider[OpenAIClient]{options: clientOptions, client: newOpenAIClient(clientOptions)}, nil
```

### 10.3 事件驱动的统一流

8 种事件类型覆盖了所有 Provider 的流式输出差异。Agent 层只需要处理标准事件，不需要知道底层是 OpenAI SSE、Anthropic SSE 还是 Google gRPC。

### 10.4 Prompt Caching 自动优化

Anthropic Provider 自动为最近消息和工具定义添加缓存标记，这是**零配置的性能优化**。用户不需要手动开启缓存，系统自动选择最优策略。

### 10.5 分层成本模型

4 种 Token 类型各有独立定价，成本计算精确反映实际消耗。特别是区分了缓存命中和缓存未命中，让使用 Anthropic Prompt Caching 的成本优势可见。

### 10.6 设计局限

1. **Mock Provider 未完成**：`ProviderMock` 分支直接 `panic("not implemented")`，影响测试覆盖
2. **Gemini 重试判断不够健壮**：通过错误消息字符串匹配判断限流（`contains(errMsg, "rate limit", "quota exceeded")`），不如检查 HTTP 状态码可靠
3. **Copilot Stream 中的重试计数 bug**：`shouldRetry` 没有捕获最大重试次数（代码注释也指出了 TODO）
4. **模型 ID 命名不一致**：`CopilotGTP35Turbo` 中有 typo（GTP 应该是 GPT）
