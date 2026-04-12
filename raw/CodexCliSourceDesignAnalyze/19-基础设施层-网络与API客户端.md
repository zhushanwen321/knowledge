# 19 - 基础设施层：网络与 API 客户端

## 概述

Codex CLI 的网络层是其与外部世界交互的桥梁，涵盖了从底层 HTTP 传输到顶层 API 集成的完整链路。这一层的设计体现了"分层抽象、多后端统一"的架构理念：底层通过 `codex-client` 提供通用的 HTTP 传输能力，中间层通过 `codex-api` 封装 OpenAI Responses API 的业务逻辑，上层通过 `models-manager` 统一管理多模型后端，而 `network-proxy` 则独立实现了沙箱网络策略执行。

相关 crate 的规模和职责：

| Crate | 代码量 | 核心职责 |
|-------|--------|---------|
| `codex-api` | ~8,083 行 | API 客户端，封装 Responses API |
| `network-proxy` | ~8,720 行 | MITM 代理，网络策略执行 |
| `codex-client` | ~1,519 行 | 通用 HTTP 客户端抽象 |
| `backend-client` | ~1,039 行 | 后端 API 客户端 |
| `models-manager` | ~2,072 行 | 模型发现与元数据管理 |
| `ollama` | ~772 行 | Ollama 本地模型集成 |
| `lmstudio` | ~443 行 | LM Studio 本地模型集成 |
| `responses-api-proxy` | ~989 行 | Responses API 调试代理 |

## 一、分层架构总览

网络层采用四层架构，每层有明确的职责边界：

```text
                    +------------------------+
                    |  业务层（core/cli）      |
                    +-----------+------------+
                                |
                    +-----------v------------+
                    |  codex-api             |  API 业务封装
                    |  (ResponsesClient 等)  |
                    +-----------+------------+
                                |
                    +-----------v------------+
                    |  codex-client          |  通用 HTTP 传输
                    |  (HttpTransport trait)  |
                    +-----------+------------+
                                |
                    +-----------v------------+
                    |  reqwest               |  底层 HTTP 库
                    +------------------------+

        +--------------------------------------------------+
        |  network-proxy（独立进程）                         |
        |  HTTP CONNECT 代理 + SOCKS5 代理 + MITM TLS 终止  |
        +--------------------------------------------------+
```

`codex-client` 定义了 `HttpTransport` trait 作为传输抽象，`codex-api` 在此基础上构建具体的 API 客户端。`network-proxy` 作为独立进程运行，为子进程的网络请求执行安全策略。

## 二、codex-client：通用 HTTP 传输层

> 源码路径：`codex-rs/codex-client/src/`

### 2.1 核心抽象

`HttpTransport` trait 是整个网络层的关键抽象点（`codex-client/src/transport.rs`）：

```rust
pub trait HttpTransport: Send + Sync {
    async fn execute(&self, req: Request) -> Result<Response, TransportError>;
    async fn stream(&self, req: Request) -> Result<StreamResponse, TransportError>;
}
```

两种方法分别对应"请求-响应"和"流式"两种交互模式。`stream` 返回 `StreamResponse`，包含状态码、响应头和字节流，供上层 SSE 解析。

`ReqwestTransport` 是默认实现，它封装 reqwest 客户端，将内部的 `Request` 模型转换为 reqwest 的请求。这个转换的关键设计：

- 支持 JSON body 和 Raw body 两种请求体
- 支持 Zstd 压缩：当启用压缩时，先序列化 JSON 为字节，再进行 Zstd 压缩，并设置 `Content-Encoding` 头
- 错误映射：reqwest 的超时错误映射为 `TransportError::Timeout`，其他网络错误映射为 `Network`

### 2.2 请求模型

`Request` 结构体（`codex-client/src/request.rs`）是一个纯数据模型，与具体的 HTTP 库解耦：

```rust
pub struct Request {
    pub method: Method,
    pub url: String,
    pub headers: HeaderMap,
    pub body: Option<RequestBody>,
    pub compression: RequestCompression,
    pub timeout: Option<Duration>,
}
```

`RequestBody` 区分 `Json(Value)` 和 `Raw(Bytes)` 两种类型。`RequestCompression` 支持 Zstd 压缩，用于减小大请求体的传输体积。

### 2.3 重试机制

重试策略（`codex-client/src/retry.rs`）采用指数退避加随机抖动的方案：

```rust
pub struct RetryPolicy {
    pub max_attempts: u64,
    pub base_delay: Duration,
    pub retry_on: RetryOn,
}

pub struct RetryOn {
    pub retry_429: bool,
    pub retry_5xx: bool,
    pub retry_transport: bool,
}
```

退避算法的实现（`backoff` 函数）：

- 以 `base_delay * 2^(attempt-1)` 为基础延迟
- 叠加 0.9-1.1 倍的随机抖动，避免多个客户端同时重试造成"惊群效应"

`run_with_retry` 是通用的重试执行器，接受一个创建请求的闭包和一个执行请求的闭包，在重试时重新构建请求。

### 2.4 SSE 流式处理

`codex-client/src/sse.rs` 提供了最小化的 SSE 解析器，将 `data:` 帧转发为 UTF-8 字符串。它通过 `eventsource_stream` crate 将字节流转为 SSE 事件流，并支持空闲超时检测。

### 2.5 遥测与追踪

`CodexHttpClient`（`codex-client/src/default_client.rs`）在每次请求发送前自动注入 OpenTelemetry 追踪头（`traceparent`、`tracestate`）。它通过 `tracing_opentelemetry` 从当前 span 上下文中提取追踪信息，注入到 HTTP 请求头中，实现了分布式追踪的自动传播。

### 2.6 自定义 CA 支持

`codex-client/src/custom_ca.rs` 提供了自定义根证书的支持，允许用户在需要企业代理或自签名证书的环境中正常工作。`build_reqwest_client_with_custom_ca` 函数接受 reqwest 的 ClientBuilder，在检测到系统或用户指定的自定义 CA 证书后，构建支持这些证书的 TLS 配置。

## 三、codex-api：API 业务封装层

> 源码路径：`codex-rs/codex-api/src/`

### 3.1 Provider：端点配置

`Provider`（`codex-api/src/provider.rs`）封装了 API 端点的完整配置：

```rust
pub struct Provider {
    pub name: String,
    pub base_url: String,
    pub query_params: Option<HashMap<String, String>>,
    pub headers: HeaderMap,
    pub retry: RetryConfig,
    pub stream_idle_timeout: Duration,
}
```

它提供了 URL 构建（`url_for_path`）、请求构建（`build_request`）、WebSocket URL 转换等能力。`RetryConfig` 封装了高层重试配置（最大重试次数、基础延迟、是否重试 429/5xx/传输错误），可转换为底层 `RetryPolicy`。

Azure 的检测逻辑（`is_azure_responses_wire_base_url`）通过匹配 URL 中的域名模式（如 `openai.azure.`、`cognitiveservices.azure.`、`azurefd.`）来自动识别 Azure 部署。

### 3.2 认证体系

`AuthProvider` trait（`codex-api/src/auth.rs`）定义了认证接口：

```rust
pub trait AuthProvider: Send + Sync {
    fn bearer_token(&self) -> Option<String>;
    fn account_id(&self) -> Option<String> { None }
}
```

`add_auth_headers` 函数将 bearer token 注入 `Authorization` 头，将 account_id 注入 `ChatGPT-Account-ID` 头。这个简单的双头设计同时支持 OpenAI 直连和 ChatGPT 两种认证模式。

### 3.3 EndpointSession：请求执行器

`EndpointSession`（`codex-api/src/endpoint/session.rs`）是所有 API 客户端的共享基础设施，将 Provider、Auth 和 Transport 组合在一起：

```rust
struct EndpointSession<T: HttpTransport, A: AuthProvider> {
    transport: T,
    provider: Provider,
    auth: A,
    request_telemetry: Option<Arc<dyn RequestTelemetry>>,
}
```

它提供两个核心方法：

- `execute` / `execute_with`：执行普通请求
- `stream_with`：执行流式请求

两者都通过 `run_with_request_telemetry` 包装，在重试循环中注入遥测回调。`make_request` 方法负责构建请求（合并 Provider 默认头、额外头、认证头和请求体）。

### 3.4 ResponsesClient：核心 API 客户端

`ResponsesClient`（`codex-api/src/endpoint/responses.rs`）是 Codex 与 OpenAI Responses API 交互的核心客户端。它的 `stream_request` 方法处理完整的请求生命周期：

1. 将 `ResponsesApiRequest` 序列化为 JSON
2. 对于 Azure 端点，调用 `attach_item_ids` 附加项目 ID
3. 构建请求头：conversation ID（`x-client-request-id`）、会话头、subagent 头
4. 设置 SSE 接受头（`text/event-stream`）
5. 可选的请求体压缩（Zstd）
6. 通过 `spawn_response_stream` 启动异步 SSE 流处理

### 3.5 SSE 事件处理链

SSE 处理是 `codex-api` 最复杂的部分（`codex-api/src/sse/responses.rs`）。

`spawn_response_stream` 首先从响应头中提取元数据：

- 速率限制快照（`parse_all_rate_limits`）
- 模型 ETag（`X-Models-Etag`）
- 服务端实际模型（`openai-model` 头）
- 推理包含标记（`x-reasoning-included` 头）
- Turn state（`x-codex-turn-state` 头）

然后在独立 tokio 任务中运行 `process_sse`，循环解析 SSE 事件。

`process_responses_event` 根据事件类型分发处理：

| 事件类型 | 处理方式 |
|---------|---------|
| `response.output_item.done` | 反序列化为 `ResponseItem` |
| `response.output_text.delta` | 提取文本增量 |
| `response.reasoning_summary_text.delta` | 推理摘要增量 |
| `response.reasoning_text.delta` | 推理内容增量 |
| `response.created` | 标记创建 |
| `response.completed` | 提取 response ID 和 token 用量 |
| `response.failed` | 错误分类与映射 |
| `response.incomplete` | 生成中断错误 |

错误分类逻辑（`process_responses_event` 中的 `response.failed` 分支）将服务端错误映射为不同级别的 `ApiError`：

- `context_length_exceeded` -> `ContextWindowExceeded`（致命）
- `insufficient_quota` -> `QuotaExceeded`（致命）
- `usage_not_included` -> `UsageNotIncluded`（致命）
- `server_is_overloaded` / `slow_down` -> `ServerOverloaded`（致命）
- `rate_limit_exceeded` -> `Retryable`（可重试，含延迟解析）
- 其他 -> `Retryable`

速率限制延迟解析（`try_parse_retry_after`）从错误消息中正则提取延迟时间，支持秒和毫秒单位。

### 3.6 API 错误桥接

`api_bridge.rs` 中的 `map_api_error` 函数将 `ApiError` 映射为 core 层的 `CodexErr`。这个映射不是简单的 1:1 转换，而是处理了许多特殊情况：

- 503 + `server_is_overloaded` / `slow_down` -> `CodexErr::ServerOverloaded`
- 400 + 无效图片 -> `CodexErr::InvalidImageRequest`
- 429 + `usage_limit_reached` -> `CodexErr::UsageLimitReached`（含 plan 类型、重置时间、速率限制快照）
- 429 + `usage_not_included` -> `CodexErr::UsageNotIncluded`

`x-error-json` 头的解析（`extract_x_error_json_code`）展示了精心设计的错误信息提取：该头是 base64 编码的 JSON，解码后提取其中的 `error.code` 字段。

### 3.7 速率限制解析

`rate_limits.rs` 实现了完整的速率限制头解析体系。支持多组速率限制（每个 limit_id 一组），每组包含：

- 主窗口：使用百分比、窗口时长、重置时间
- 副窗口：同上
- 信用额度：是否有额度、是否无限、余额

头命名约定为 `x-{limit_id}-primary-used-percent` 等。`parse_all_rate_limits` 会自动扫描所有匹配的头，提取所有速率限制组。

### 3.8 其他端点客户端

`codex-api/src/endpoint/` 下还包含其他端点客户端：

- `compact.rs`：上下文压缩端点
- `memories.rs`：记忆摘要端点
- `models.rs`：模型列表端点
- `realtime_call.rs`：实时语音通话端点
- `realtime_websocket/`：实时 WebSocket 通信（含 v1/v2 协议）
- `responses_websocket.rs`：基于 WebSocket 的 Responses API

## 四、network-proxy：网络代理与安全策略

> 源码路径：`codex-rs/network-proxy/src/`

### 4.1 架构设计

`network-proxy` 是 Codex CLI 沙箱安全模型的核心组件。它作为独立进程运行，拦截子进程的所有网络请求，根据安全策略决定是否放行。

代理提供两种协议：

1. **HTTP 代理**（`http_proxy.rs`）：处理 HTTP 请求和 HTTPS CONNECT 隧道
2. **SOCKS5 代理**（`socks5.rs`）：处理 TCP 和 UDP 代理请求

两种代理共享相同的策略引擎（`NetworkProxyState`）和策略决策器（`NetworkPolicyDecider`）。

### 4.2 网络策略决策

策略决策的核心流程在 `network_policy.rs` 的 `evaluate_host_policy` 中：

```text
请求到达
  |
  v
state.host_blocked() 查询主机策略
  |
  +-- Allowed -> 放行
  |
  +-- Blocked(NotAllowed) -> 咨询 NetworkPolicyDecider
  |     |
  |     +-- Decider 返回 Allow -> 放行（标记为 policy_override）
  |     +-- Decider 返回 Deny -> 拒绝
  |     +-- Decider 返回 Ask -> 拒绝（需要用户确认）
  |
  +-- Blocked(其他原因) -> 直接拒绝
```

`NetworkPolicyDecider` trait 允许外部注入自定义决策逻辑。决策结果分为三种：

- `Allow`：放行
- `Deny`：直接拒绝
- `Ask`：需要用户交互确认（在代理层面视为拒绝）

所有策略决策都会生成审计事件（`emit_policy_audit_event`），记录完整的决策上下文：范围（domain/non_domain）、决策、来源、原因、协议、主机、端口、方法、客户端地址、是否覆盖等。

### 4.3 MITM TLS 终止

对于 HTTPS 流量，代理采用 MITM（中间人）方式实现策略执行（`mitm.rs`）：

1. 客户端发起 CONNECT 隧道请求
2. 代理用本地 CA 签发的证书终止 TLS
3. 在 TLS 终止后，对内部 HTTP 请求执行策略检查
4. 根据策略结果放行或拒绝

`ManagedMitmCa` 管理本地 CA 的加载/创建和叶子证书的签发。`MitmState` 包含 CA、上游客户端和配置。

MITM 层的安全防御：

- **主机一致性校验**：内部请求的 Host 头必须与 CONNECT 目标匹配，防止通过隧道访问不同主机
- **DNS 重绑定防御**：即使 CONNECT 时域名解析为外部 IP，在 MITM 处理内部请求时会重新检查目标 IP 是否为本地/私有地址
- **方法限制**：根据网络模式限制 HTTP 方法（如限制模式只允许 GET/HEAD/OPTIONS）
- **嵌套 CONNECT 禁止**：MITM 内部不允许 CONNECT 请求

### 4.4 环境变量注入

`apply_proxy_env_overrides`（`proxy.rs`）负责将代理地址注入到子进程的环境变量中。覆盖范围极其广泛，覆盖了主流开发工具的代理变量：

- HTTP/HTTPS：`HTTP_PROXY`、`HTTPS_PROXY` 及小写变体
- WebSocket：`WS_PROXY`、`WSS_PROXY`
- 包管理器：npm、yarn、bundle、pip、docker
- FTP：`FTP_PROXY`
- 通用：`ALL_PROXY`、`NO_PROXY`

`NO_PROXY` 默认值排除了本地回环和私有网络段（`localhost`、`127.0.0.1`、`10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16` 等），确保本地 IPC 不走代理。

macOS 上，当 SOCKS5 启用时，会自动配置 `GIT_SSH_COMMAND` 使用 SOCKS5 代理（通过 `nc -X 5`），同时保留已有的 SSH 包装器（如 Secretive/Teleport）。

### 4.5 网络模式

`NetworkMode`（定义在 `config.rs`）控制网络访问级别：

- **Full**：完全网络访问，HTTP 代理只做审计
- **Limited**：受限模式，只允许 GET/HEAD/OPTIONS 方法
- **Disabled**：禁用网络

每种模式影响方法允许列表和策略决策。

### 4.6 域名权限配置

`NetworkDomainPermissions` 实现了域名级别的权限控制。权限分为三级（`None < Allow < Deny`），Deny 优先于 Allow。支持通配符模式匹配。

### 4.7 Builder 模式

`NetworkProxyBuilder` 提供了灵活的代理构建方式：

```rust
NetworkProxy::builder()
    .state(state)
    .http_addr(addr)
    .socks_addr(addr)
    .managed_by_codex(true)
    .policy_decider(decider)
    .blocked_request_observer(observer)
    .build()
    .await?
```

`managed_by_codex` 标志决定端口分配策略：Codex 管理时使用随机临时端口（更安全），非管理时使用配置文件中的固定端口。Windows 上会先尝试固定端口，失败后回退到临时端口。

## 五、models-manager：模型发现与管理

> 源码路径：`codex-rs/models-manager/src/`

### 5.1 架构

`ModelsManager` 是模型元数据的中心管理器。它协调三个数据源：

1. **内嵌目录**（`models.json`）：随二进制分发的默认模型列表
2. **远程 API**（`/models` 端点）：运行时从服务端获取最新模型列表
3. **磁盘缓存**（`models_cache.json`）：缓存的远程模型列表

### 5.2 刷新策略

`RefreshStrategy` 定义了三种刷新模式：

| 策略 | 行为 |
|------|------|
| `Online` | 总是从网络获取，忽略缓存 |
| `Offline` | 只使用缓存，不请求网络 |
| `OnlineIfUncached` | 缓存可用时用缓存，否则从网络获取 |

`list_models` 和 `get_default_model` 都接受刷新策略参数。当使用自定义模型目录（`CatalogMode::Custom`）时，刷新被完全跳过。

### 5.3 模型匹配

模型查找采用"最长前缀匹配"策略（`find_model_by_longest_prefix`）：在所有候选模型中，找到 slug 是请求模型名前缀的最长匹配。例如，请求 `gpt-5.3-codex-2025-04` 时，会匹配 `gpt-5.3-codex` 而不是 `gpt-5.3`。

对于命名空间模型（如 `custom/gpt-5.3-codex`），`find_model_by_namespaced_suffix` 会剥离命名空间前缀后重试匹配。这个功能仅限 ASCII 字母数字下划线的命名空间，避免过度泛化匹配。

### 5.4 模型元数据覆盖

`with_config_overrides`（`model_info.rs`）允许用户配置覆盖模型的默认行为：

- `model_supports_reasoning_summaries`：启用推理摘要
- `model_context_window`：覆盖上下文窗口大小
- `model_auto_compact_token_limit`：设置自动压缩的 token 上限
- `tool_output_token_limit`：工具输出的 token 限制
- `base_instructions`：自定义系统指令
- `personality_enabled`：是否启用人格模板

### 5.5 缓存管理

`ModelsCacheManager` 负责模型缓存的持久化，使用文件锁避免并发写入冲突。缓存 TTL 默认 300 秒，每次成功使用缓存时自动续期。

## 六、多模型后端支持

### 6.1 Ollama 集成

> 源码路径：`codex-rs/ollama/src/`

`OllamaClient` 提供了与本地 Ollama 实例的完整集成：

- **服务发现**：探测 Ollama 服务器是否可达（原生 `/api/tags` 和 OpenAI 兼容 `/v1/models` 两种端点）
- **模型列表**：获取本地可用模型
- **版本检查**：查询 Ollama 版本，验证是否支持 Responses API（最低要求 0.13.4）
- **模型拉取**：流式拉取模型，支持进度报告

`ensure_oss_ready` 是 OSS 模式的入口函数，自动完成环境准备：检测服务 -> 查询模型列表 -> 按需拉取。

### 6.2 LM Studio 集成

> 源码路径：`codex-rs/lmstudio/src/`

`LMStudioClient` 提供了与 LM Studio 的集成，功能类似但更轻量：

- 服务发现：通过 `/models` 端点
- 模型加载：通过 `/responses` 端点发送空请求
- 模型下载：调用 `lms get` CLI 命令
- 自动查找 `lms` 二进制路径（PATH -> `~/.lmstudio/bin/lms`）

### 6.3 统一接口

所有模型后端（OpenAI、Ollama、LM Studio）最终都通过 `ModelProviderInfo` 配置和 `Provider` 抽象统一到同一个 API 调用链路中。差异在于：

- `base_url` 不同（OpenAI 用 `api.openai.com`，Ollama 用 `localhost:11434`）
- 认证方式不同（OpenAI 用 bearer token，本地模型无认证）
- Wire API 可能不同（Responses vs Chat Completions）

`models-manager` 中的 `fetch_and_update_models` 展示了这个统一流程：从 `ModelProviderInfo` 创建 `Provider`，构建认证，通过统一的 `ModelsClient` 获取模型列表。

## 七、responses-api-proxy：调试代理

> 源码路径：`codex-rs/responses-api-proxy/src/`

### 7.1 设计意图

`responses-api-proxy` 是一个轻量级的 HTTP 代理，用于开发调试。它拦截发往 OpenAI Responses API 的请求，转发到上游（默认 `api.openai.com/v1/responses`），并可选地将请求/响应 dump 到磁盘。

### 7.2 架构

基于 `tiny_http` 构建，采用同步阻塞模型：

1. 监听本地端口（默认随机临时端口）
2. 只允许 `POST /v1/responses`，其他请求返回 403
3. 读取请求体，转发到上游
4. 将上游响应流式回传给客户端
5. 支持 dump 目录记录完整的请求/响应交换

安全设计：API key 通过 stdin 传入（`read_auth_header_from_stdin`），转发时使用 `set_sensitive(true)` 标记，避免日志泄露。上游 Host 头从 URL 自动构建。

### 7.3 启动信息

代理启动时将端口和 PID 写入 JSON 文件（`--server-info` 参数），方便调用方发现代理地址。支持 HTTP shutdown 端点（`GET /shutdown`）。

## 八、backend-client：后端管理客户端

> 源码路径：`codex-rs/backend-client/src/`

`backend-client` 是面向 Codex 后端服务的管理 API 客户端，与 `codex-api` 的定位不同：后者是面向 AI 模型的请求客户端，前者是面向平台管理的操作客户端。

它支持两种路径风格（`PathStyle`）：

- `CodexApi`：`/api/codex/...` 路径前缀
- `ChatGptApi`：`/wham/...` 路径前缀（ChatGPT 的内部 API 网关 "WHAM"）

`base_url` 会自动规范化：如果指向 `chatgpt.com` 或 `chat.openai.com` 但不含 `/backend-api`，会自动追加。

提供的 API 包括：

- 速率限制查询（`get_rate_limits`）
- 任务管理（`list_tasks`、`get_task_details`、`create_task`）
- 配置文件获取（`get_config_requirements_file`）
- Turn 兄弟查询（`list_sibling_turns`）

错误处理区分 `UnexpectedStatus`（含 HTTP 状态码、URL、body）和 `Other`（其他错误），401 检测（`is_unauthorized`）用于认证恢复流程。

## 九、设计精妙之处

### 9.1 传输抽象与业务解耦

`HttpTransport` trait 的设计使得测试和替换底层 HTTP 库成为可能。业务层（`codex-api`）完全不知道 reqwest 的存在，它只与 `Request`/`Response`/`StreamResponse` 这些纯数据模型交互。这使得：

- 测试时可以注入 mock transport
- 未来可以替换为其他 HTTP 库而不影响业务代码
- 压缩、重试等横切关注点集中在传输层

### 9.2 多层错误映射

错误处理采用了精心设计的三层映射：

```text
reqwest::Error
  -> TransportError（codex-client，传输层错误）
    -> ApiError（codex-api，API 语义错误）
      -> CodexErr（core，业务错误）
```

每一层只关注自己层级的错误语义，上层错误通过 `From` 实现自动转换。`map_api_error` 中的特殊情况处理（如从 429 响应中提取 usage_limit_reached）展示了 API 错误的精细化分类。

### 9.3 MITM 代理的安全纵深

网络代理的安全设计体现了纵深防御思想：

- **策略层**：域名白名单/黑名单 + 可注入的自定义 Decider
- **协议层**：根据网络模式限制 HTTP 方法
- **TLS 层**：MITM 证书终止，确信 HTTPS 流量可见
- **防御层**：主机一致性校验、DNS 重绑定防御、嵌套 CONNECT 禁止
- **审计层**：所有策略决策生成结构化审计事件
- **环境层**：全面覆盖代理环境变量，确保子进程无法绕过

### 9.4 模型发现的三级缓存

模型管理采用了"内嵌 -> 远程 -> 磁盘"的三级数据源策略，配合 ETag 增量更新，在保证实时性的同时最小化网络请求。`OnlineIfUncached` 策略在启动时优先使用缓存快速响应，后台按需刷新。

### 9.5 速率限制的双通道解析

速率限制信息同时从两个通道获取：

- HTTP 响应头（`x-codex-primary-used-percent` 等）
- SSE 事件体（`codex.rate_limits` 事件类型）

两个通道互为补充：响应头在流开始时就可用，SSE 事件则在流过程中动态更新。

### 9.6 代理环境变量的覆盖策略

`apply_proxy_env_overrides` 的设计考虑了实际开发环境的复杂性：同时覆盖 16+ 种代理变量名（含大小写变体），确保几乎所有工具都能正确走代理。而 `NO_PROXY` 排除本地和私有网络段，保证本地 IPC 不受代理影响。macOS 上对 `GIT_SSH_COMMAND` 的处理（保留已有值，仅提供 fallback）则尊重了用户现有的 SSH 代理配置。
