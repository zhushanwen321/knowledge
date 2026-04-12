# 其他系统 - 云服务与 Connectors

> 源码路径：`codex-rs/cloud-tasks/`、`codex-rs/cloud-tasks-client/`、`codex-rs/cloud-tasks-mock-client/`、`codex-rs/cloud-requirements/`、`codex-rs/connectors/`、`codex-rs/plugin/`、`codex-rs/responses-api-proxy/`、`codex-rs/codex-backend-openapi-models/`

## 概览

Codex CLI 的云服务层由多个协作 crate 组成，提供远端任务执行、企业策略管控、第三方连接器和 API 代理等能力。这些模块将 CLI 从纯本地工具扩展为云端协作平台，支持企业管理员统一管控开发环境。

```text
codex cloud (CLI 子命令)
    |
    +-- cloud-tasks/          TUI 交互层 + 命令行入口
    |   +-- cloud-tasks-client/    HTTP 客户端 + CloudBackend trait
    |   +-- cloud-tasks-mock-client/  测试用 Mock 实现
    |
    +-- cloud-requirements/   企业策略从云端拉取
    +-- connectors/           第三方 App 连接器目录
    +-- plugin/               插件加载与能力摘要
    +-- responses-api-proxy/  OpenAI API 代理
    +-- codex-backend-openapi-models/  后端 API 类型定义
```

---

## 一、云任务系统

### 1.1 架构分层

云任务系统分三层设计：

- **API 抽象层**（`cloud-tasks-client/src/api.rs`）：定义 `CloudBackend` trait，是所有云操作的统一接口
- **HTTP 实现层**（`cloud-tasks-client/src/http.rs`）：`HttpClient` 实现 `CloudBackend`，与 ChatGPT 后端通信
- **交互层**（`cloud-tasks/src/`）：包含 TUI 界面和 CLI 子命令两种交互模式

`CloudBackend` trait 定义了以下核心操作：

| 方法 | 职责 |
|------|------|
| `list_tasks` | 分页列出云任务，支持环境过滤 |
| `get_task_summary` | 获取单个任务的元数据 |
| `get_task_diff` | 获取任务的 unified diff |
| `get_task_text` | 获取对话文本（prompt + assistant messages） |
| `list_sibling_attempts` | 列出同一任务的多次尝试（best-of-N） |
| `apply_task_preflight` | 预检：dry-run 验证 patch 能否干净应用 |
| `apply_task` | 实际将 patch 应用到本地工作树 |
| `create_task` | 在云端创建新任务 |

这种 trait 抽象使得 TUI、CLI 子命令、测试可以共用同一套逻辑，而 Mock 客户端可以在测试中替换真实 HTTP 调用。

### 1.2 任务生命周期

```text
用户提交 prompt + environment + git_ref
    |
    v
create_task() --> [Pending] --> 云端执行
    |
    v
轮询 get_task_summary()
    |
    +-- TaskStatus::Pending   (执行中)
    +-- TaskStatus::Ready     (完成，有 diff)
    +-- TaskStatus::Applied   (已应用到本地)
    +-- TaskStatus::Error     (执行失败)
    |
    v
get_task_diff() --> 查看变更
    |
    v
apply_task_preflight() --> 预检冲突
    |
    v
apply_task() --> git apply 到本地
```

任务创建时，客户端通过 `resolve_git_ref()` 自动解析当前 Git 分支作为云端执行的代码基础。解析优先级：用户指定的 `--branch` 参数 > 当前分支 > 默认分支 > "main"。环境 ID 通过 `resolve_environment_id()` 解析，支持精确 ID 匹配和 label 模糊匹配。

### 1.3 Best-of-N 多次尝试

`create_task` 接受 `best_of_n` 参数（1-4），云端会对同一 prompt 执行多次独立尝试。每个尝试对应一个 "turn"，通过 `sibling_turn_ids` 关联。TUI 中用 Tab/Shift+Tab 在尝试间切换，`AttemptView` 维护每个尝试的 diff 和文本内容。选择逻辑按 `attempt_placement` 排序，未指定时按创建时间排序。

### 1.4 Apply 机制

Apply 操作不是在云端执行，而是在本地通过 `git apply` 完成。`http.rs` 中的 `Apply::run()` 方法将云端返回的 unified diff 作为 `ApplyGitRequest` 传给 `codex_git_utils::apply_git_patch`。

关键设计点：
- **preflight 模式**：`preflight=true` 时只验证不修改，`git apply --check` 语义
- **diff_override**：当选择非默认尝试时，通过此参数传入指定尝试的 diff
- **格式校验**：`is_unified_diff()` 验证 diff 格式，非 unified diff 直接拒绝
- **三态结果**：`ApplyStatus` 为 Success / Partial / Error，Partial 表示部分文件应用成功

### 1.5 环境自动检测

`env_detect.rs` 实现了两级环境发现：

1. **By-repo 查询**：解析本地 Git remote origin（支持 SSH/HTTPS 多种 GitHub URL 格式），向 `/wham/environments/by-repo/{platform}/{owner}/{repo}` 查询关联的云环境
2. **全局列表兜底**：若 by-repo 无结果，获取 `/wham/environments` 全量列表

环境选择策略：精确 label 匹配 > 唯一环境直接选 > pinned 环境 > task_count 最高的环境。

### 1.6 TUI 事件驱动架构

TUI 主循环（`lib.rs` 的 `run_main`）采用 `tokio::select!` 事件驱动模型：

```rust
tokio::select! {
    redraw_rx  --> 处理合并帧请求（spinner 动画、paste-burst flush）
    rx         --> 处理 AppEvent（任务加载完成、diff 加载完成、apply 结果等）
    events     --> 处理终端按键/粘贴/resize 事件
}
```

**帧合并调度器**是一个精巧的设计：多个请求帧被合并到最早的 deadline，避免频繁重绘。spinner 在 loading 期间以 600ms 间隔自动刷新，非 loading 时停止以节省 CPU。

AppEvent 枚举覆盖所有异步操作的结果：`TasksLoaded`、`DetailsDiffLoaded`、`DetailsMessagesLoaded`、`AttemptsLoaded`、`NewTaskSubmitted`、`ApplyPreflightFinished`、`ApplyFinished`、`EnvironmentAutodetected`、`EnvironmentsLoaded`。每个事件都携带足够的信息让 UI 立即更新状态。

### 1.7 CLI 子命令模式

除 TUI 外，cloud-tasks 还提供非交互式子命令：

| 命令 | 用途 |
|------|------|
| `codex cloud exec` | 提交任务到云端，打印任务 URL |
| `codex cloud status` | 查看单个任务状态 |
| `codex cloud list` | 列出任务（支持 JSON 输出和分页） |
| `codex cloud diff` | 输出任务的 unified diff |
| `codex cloud apply` | 应用任务的 diff 到本地 |

`exec` 命令支持从 stdin 读取 prompt（`-` 参数），方便管道操作。`list` 命令的 JSON 模式适合脚本集成。

### 1.8 Mock 客户端

`cloud-tasks-mock-client` 实现了完整的 `CloudBackend`，提供按环境 ID 变化的预置数据。Debug 构建中通过环境变量 `CODEX_CLOUD_TASKS_MODE=mock` 激活。这使得开发者无需真实后端即可测试 TUI 和 CLI 流程。

---

## 二、云端策略管控（cloud-requirements）

### 2.1 设计定位

cloud-requirements 是企业安全管控的核心环节。它从 ChatGPT 后端拉取 `requirements.toml` 格式的配置，覆盖本地的 `requirements.toml`。仅对 Business（含 Enterprise CBP）和 Enterprise 计划的 ChatGPT 认证用户生效。

关键原则是 **fail-closed**：如果云策略无法加载，Codex 拒绝继续运行，而不是回退到宽松默认值。这对企业安全至关重要。

### 2.2 加载流程

```text
CloudRequirementsService::fetch()
    |
    +-- 检查认证类型和计费计划（仅 business/enterprise）
    |
    +-- 尝试读取本地缓存
    |   +-- 验证 HMAC-SHA256 签名
    |   +-- 验证 auth identity 匹配（chatgpt_user_id + account_id）
    |   +-- 验证未过期（30 分钟 TTL）
    |   +-- 任何一项失败 --> 走网络拉取
    |
    +-- fetch_with_retries()
        +-- 最多 5 次重试，指数退避
        +-- 区分 Retryable / Unauthorized 两种错误
        +-- Unauthorized 时触发 auth recovery（刷新 token）
        +-- 解析成功后写入签名缓存
        +-- 解析失败（无效 TOML）立即失败，不重试
```

### 2.3 缓存安全

缓存文件采用 HMAC-SHA256 签名保护，防止篡改：

- 签名密钥硬编码在客户端（`CLOUD_REQUIREMENTS_CACHE_WRITE_HMAC_KEY`）
- 支持多密钥验证（`CLOUD_REQUIREMENTS_CACHE_READ_HMAC_KEYS`），便于密钥轮换
- 缓存内容绑定 auth identity，不同用户/账户的缓存互不可用
- 30 分钟 TTL，5 分钟后台刷新间隔

缓存文件（`cloud-requirements-cache.json`）结构：

```json
{
  "signed_payload": {
    "cached_at": "2025-01-01T00:00:00Z",
    "expires_at": "2025-01-01T00:30:00Z",
    "chatgpt_user_id": "user-12345",
    "account_id": "account-12345",
    "contents": "allowed_approval_policies = [\"never\"]"
  },
  "signature": "<base64 HMAC-SHA256>"
}
```

### 2.4 策略内容

云策略覆盖 `ConfigRequirementsToml` 的所有字段：

| 字段 | 控制范围 |
|------|---------|
| `allowed_approval_policies` | 允许的审批策略白名单 |
| `allowed_sandbox_modes` | 允许的沙箱模式白名单 |
| `allowed_web_search_modes` | 允许的搜索模式白名单 |
| `guardian_policy_config` | Guardian 安全策略 |
| `feature_requirements` | 功能开关 |
| `mcp_servers` | 允许的 MCP 服务器配置 |
| `apps` | 第三方应用启用/禁用 |
| `rules` | 自定义规则 |
| `enforce_residency` | 数据驻留要求 |
| `network` | 网络策略 |

`apps` 字段允许企业管理员从云端控制哪些第三方连接器可用。例如 `[apps.connector_xxx] enabled = false` 可以禁用特定连接器。

### 2.5 后台刷新

通过 `refresher_task_slot()` 管理一个全局的后台刷新任务，每 5 分钟刷新一次缓存。使用 `OnceLock + Mutex` 确保单实例运行，新任务启动时自动 abort 旧任务。这保证了长时间运行的 CLI 会话始终使用最新的策略。

### 2.6 认证恢复

当拉取云策略收到 401 响应时，系统自动触发 `AuthManager::unauthorized_recovery()` 流程：从磁盘重新加载认证信息，用新 token 重试。如果恢复失败且属于永久性错误（如用户已登出），立即终止并提示用户重新登录。

---

## 三、Connectors 连接器

### 3.1 设计目标

connectors crate 管理第三方应用的发现和展示。它从 ChatGPT 后端的连接器目录 API 获取可用应用列表，转换成 `AppInfo` 结构供上层使用。

### 3.2 数据源

连接器来自两个 API 端点：
- `/connectors/directory/list`：公共目录，支持分页（`nextToken`）
- `/connectors/directory/list_workspace`：企业 workspace 安装的应用

企业账户会合并两个数据源。

### 3.3 合并逻辑

`merge_directory_apps()` 按 `id` 去重合并，优先保留非空字段。`DirectoryApp` 的 `branding`、`app_metadata`、`logo_url` 等字段都采用"保留第一个非空值"策略。`HIDDEN` 可见性的应用被过滤掉。

### 3.4 缓存机制

使用全局静态缓存 `ALL_CONNECTORS_CACHE`，TTL 1 小时。缓存 key 包含 `chatgpt_base_url + account_id + chatgpt_user_id + is_workspace_account`，确保不同认证上下文互不干扰。缓存使用 `StdMutex`（非 tokio Mutex），因为操作非常快且在异步上下文中不持有跨 await 锁。

---

## 四、Plugin 插件系统

### 4.1 核心数据模型

plugin crate 定义了插件系统的类型系统：

- **`PluginId`**：格式为 `<plugin_name>@<marketplace_name>`，各段只允许 ASCII 字母、数字、`_`、`-`
- **`LoadedPlugin<M>`**：已加载的插件实例，包含配置名、manifest 信息、skill roots、MCP servers、app connectors
- **`PluginLoadOutcome<M>`**：批量加载结果，聚合所有插件的能力
- **`PluginCapabilitySummary`**：面向 telemetry 和 prompt 的插件能力摘要

### 4.2 插件能力

一个活跃插件（`is_active()`：enabled 且无 error）可能提供三种能力：

1. **Skills**：通过 `skill_roots` 提供技能定义文件
2. **MCP Servers**：通过 `mcp_servers` HashMap 提供 MCP 服务器配置
3. **App Connectors**：通过 `apps` 字段（`Vec<AppConnectorId>`）提供应用连接器

`PluginLoadOutcome` 的 `effective_*` 方法收集所有活跃插件的能力，去重合并：

- `effective_skill_roots()`：收集排序去重后的 skill 路径
- `effective_mcp_servers()`：同名 MCP 服务器取第一个
- `effective_apps()`：按出现顺序去重

### 4.3 插件与 Skills 的关系

plugin crate 是 Skills 系统的基础设施层。它负责发现和加载插件，而 Skills 的具体执行逻辑在上层。`EffectiveSkillRoots` trait 使其他 crate 可以依赖 `codex-plugin` 而不需要知道 MCP 配置的具体类型参数 `M`。

### 4.4 安全考虑

`prompt_safe_plugin_description()` 对插件描述做了两件事：
- 合并空白字符
- 截断到 1024 字符上限

这是为了防止恶意插件通过超长描述污染 prompt 上下文。

---

## 五、API 代理（responses-api-proxy）

### 5.1 设计目标

responses-api-proxy 是一个本地 HTTP 代理，拦截发往 OpenAI `/v1/responses` 的请求并转发到上游。主要用于开发和测试场景。

### 5.2 工作方式

1. 启动时从 stdin 读取 auth header（通过 `read_auth_header_from_stdin`）
2. 绑定 localhost 随机端口（或指定端口）
3. 将端口信息写入 `--server-info` 指定的 JSON 文件
4. 对每个请求：只允许 `POST /v1/responses`，其他路径返回 403
5. 转发时替换 Authorization header 为预读的 auth，设置正确的 Host header
6. 使用 `tiny_http` 作为 HTTP 服务器，`reqwest::blocking` 作为客户端

### 5.3 请求转储

`ExchangeDumper` 支持将请求/响应完整记录到 `--dump-dir` 目录。每个交换有唯一序号和时间戳前缀。关键安全措施：
- Authorization 和 Cookie header 在转储中被替换为 `[REDACTED]`
- 响应体通过 `ResponseBodyDump` 包装器在读取的同时 tee 到文件

`auth_header` 使用 `HeaderValue::from_static()` + `set_sensitive(true)`，确保 reqwest 的日志也不会泄露密钥。

### 5.4 进程加固

main.rs 使用 `codex_process_hardening::pre_main_hardening()` 在程序入口处执行安全加固（如限制信号处理、关闭文件描述符继承等），与其他 Codex 二进制保持一致。

---

## 六、后端 OpenAPI 模型

### 6.1 代码生成

`codex-backend-openapi-models` 完全由 OpenAPI 规范自动生成，不包含手写类型。`src/models/` 下的文件由 regen 脚本更新。

主要模型包括：
- `TaskListItem`：任务列表项
- `TaskResponse`/`CodeTaskDetailsResponse`：任务详情
- `ConfigFileResponse`：配置文件响应
- `CreditStatusDetails`/`RateLimitStatusDetails`：用量状态
- `ExternalPullRequestResponse`/`GitPullRequest`：PR 关联信息
- `PaginatedListTaskListItem`：分页列表

### 6.2 使用方式

`cloud-tasks-client` 的 HTTP 层通过 `backend::Client` 调用这些模型。`CodeTaskDetailsResponseExt` trait（定义在 `backend-client` crate）为生成的模型添加便捷方法，如 `unified_diff()`、`assistant_text_messages()`、`user_text_prompt()` 等，将原始 JSON 结构转换为更易用的形式。

---

## 七、设计决策分析

### 7.1 为什么需要云任务

Codex CLI 的核心是本地执行，但云任务解决了几类本地无法覆盖的场景：

- **CI/CD 集成**：`codex cloud exec` 可以在自动化流水线中提交任务
- **无本地环境**：用户可以在没有完整开发环境的机器上提交任务
- **长时间运行**：耗时任务无需占用本地终端
- **团队协作**：任务结果有 URL 可分享（`https://chatgpt.com/codex/tasks/{id}`）

### 7.2 本地 vs 云端的分界线

关键的设计决策是：**diff 应用在本地，不在云端**。

云端负责：prompt 处理、代码生成、diff 计算。
本地负责：diff 审查、冲突检测、最终 apply。

这意味着用户始终保持对代码变更的最终控制权。preflight 机制让用户在 apply 前了解冲突情况。`apply_task()` 实际调用的是 `git apply`，用户可以用 `git reset` 回退。

### 7.3 企业管控的安全模型

cloud-requirements 的 fail-closed 设计反映了一个核心理念：**企业策略不可绕过**。

- 策略从云端拉取，用户无法修改本地文件来绕过
- 缓存有签名保护，防止篡改
- 缓存绑定 auth identity，防止用户间策略泄漏
- 后台 5 分钟刷新，策略变更快速生效
- 所有失败场景（网络超时、认证失败、解析错误）都导致拒绝运行

### 7.4 可测试性设计

整个云服务层高度重视可测试性：

- `CloudBackend` trait 使得 `MockClient` 可以替代真实 HTTP 调用
- `CloudRequirementsService` 通过 `RequirementsFetcher` trait 解耦网络层
- `GitInfoProvider` trait 使得 Git 相关逻辑可以用 Stub 测试
- `SequenceFetcher`、`StaticFetcher`、`PendingFetcher` 等测试工具覆盖了各种异步场景

### 7.5 双路径后端兼容

HTTP 层通过 `base_url` 的路径风格判断使用 "wham"（ChatGPT 后端）还是 "codex-api"（独立 API）路径格式。这种设计使得同一客户端代码可以对接不同的后端部署。
