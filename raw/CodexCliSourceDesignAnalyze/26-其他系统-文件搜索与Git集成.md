# 26 - 其他系统：文件搜索与 Git 集成

## 概述

Codex CLI 的文件搜索与 Git 集成系统由四个独立模块组成，分别负责模糊文件搜索、Git 操作封装、commit 归因和文件监视。这些模块共同为 Agent 提供了"感知文件系统"和"操作 Git 仓库"的基础能力。

| 模块 | 代码位置 | 核心职责 |
|------|---------|---------|
| file-search | `codex-rs/file-search/` | 基于 nucleo 的模糊文件搜索 |
| git-utils | `codex-rs/git-utils/` | Git 操作封装（patch 应用、快照管理） |
| commit attribution | `codex-rs/core/src/commit_attribution.rs` | commit 归属标注 |
| file watcher | `codex-rs/core/src/file_watcher.rs` | 多订阅者文件变更监视 |

---

## 一、文件搜索系统

> 源码：`codex-rs/file-search/src/lib.rs`（约 1200 行，含测试）

### 1.1 架构选型：nucleo + ignore

file-search 没有自己实现 BM25 搜索。它使用两个成熟 crate 的组合：

- **nucleo**：Sublime 风格的模糊匹配引擎，源自 Helix 编辑器项目，提供高性能的路径模糊搜索
- **ignore**：ripgrep 使用的目录遍历库，原生支持 `.gitignore` 语义

这个选型的核心考量是：Codex CLI 需要的是"快速定位文件路径"而非"全文内容搜索"。模糊匹配比 BM25 更适合路径匹配场景，因为它天然支持字符级的部分匹配和不连续匹配。

### 1.2 双线程架构

搜索系统采用 walker + matcher 双线程模型：

```text
walker_worker（遍历线程）          matcher_worker（匹配线程）
    |                                    |
    | WalkBuilder 遍历目录树             | select! 事件循环
    | ↓                                  | ↓
    | injector.push(path) ── nucleo ──→ | nucleo.tick() 匹配
    |                                    | ↓
    | WalkComplete 信号 ──────────────→ | 输出 FileSearchSnapshot
    |                                    | ↓
    |                                    | reporter.on_complete()
```

**walker_worker** 使用 `ignore::WalkBuilder` 并行遍历目录树。遍历到的每个文件路径通过 `nucleo::Injector` 推入匹配引擎。walker 每 1024 个条目检查一次取消标志，避免长时间不响应取消请求。

**matcher_worker** 是核心事件循环，通过 crossbeam 的 `select!` 宏同时监听四类信号：

| 信号 | 触发条件 | 处理行为 |
|------|---------|---------|
| `QueryUpdated` | 用户更新搜索词 | 重新解析 pattern，触发即时通知 |
| `NucleoNotify` | nucleo 内部通知 | 延迟 10ms 后 tick（去抖动） |
| `WalkComplete` | 遍历结束 | 触发即时通知 |
| `Shutdown` | session 销毁 | 退出循环 |

matcher 在 `nucleo.tick()` 返回 `changed=true` 时，从 snapshot 中取出匹配结果，构建 `FileSearchSnapshot` 并通过 `SessionReporter` 回调通知上层。

### 1.3 会话式搜索接口

搜索系统提供两种使用模式：

**同步模式**（`run` 函数）：创建 session，发送查询，阻塞等待完成。适合 CLI 一次性搜索。

**会话模式**（`create_session` 函数）：创建长期存在的 session，支持多次 `update_query`。session 在 Drop 时自动发送 Shutdown 信号。适合 TUI 中用户边打字边搜索的场景。

会话模式的关键设计是**增量解析**：当新查询是旧查询的扩展（如 `"f"` -> `"fi"` -> `"fil"`），nucleo 会复用之前的匹配状态而非重新计算，大幅减少打字过程中的计算开销。

### 1.4 .gitignore 处理

walker 使用 `require_git(true)` 标志，使 `.gitignore` 行为与 git 本身一致：只有在 git 仓库内部时才读取 `.gitignore`。这避免了一个实际问题——用户 home 目录的 `.gitignore` 中如果写了 `*`，会导致所有文件被忽略。测试用例 `parent_gitignore_outside_repo_does_not_hide_repo_files` 专门覆盖了这个回归场景。

---

## 二、Git 工具系统

> 源码：`codex-rs/git-utils/`（约 4000 行）

### 2.1 模块结构

```text
git-utils/src/
├── lib.rs          # 公共类型：GitSha, GhostCommit
├── operations.rs   # 底层 git 命令执行
├── apply.rs        # git apply 封装与输出解析
├── ghost_commits.rs # 快照创建与恢复
├── info.rs         # 仓库信息查询（异步）
├── branch.rs       # 分支操作
├── errors.rs       # 统一错误类型
└── platform.rs     # 跨平台符号链接
```

### 2.2 设计哲学：命令行 Git 而非 libgit2

git-utils 选择通过 `std::process::Command` 调用系统 git 命令，而非使用 libgit2 绑定。这个决策的好处：

- 零 FFI 依赖，编译简单
- 行为与用户实际 git 版本一致
- 不需要处理 libgit2 的内存安全和版本兼容问题

代价是无法获得内存中的对象模型，每次操作都是进程调用。

### 2.3 Ghost Commit 系统

Ghost Commit 是 git-utils 的核心创新，为 Codex CLI 提供"撤销"能力。

**创建流程**：

1. `ensure_git_repository` 验证仓库
2. `capture_status_snapshot` 通过 `git status --porcelain=2 -z` 一次性获取工作树状态
3. 创建临时 index 文件（`GIT_INDEX_FILE` 环境变量），避免污染用户 index
4. `git read-tree HEAD` 填充临时 index
5. `git add --all` 将变更和 untracked 文件加入临时 index
6. `git write-tree` 写入 tree 对象
7. `git commit-tree` 创建 detached commit（不更新任何 ref）

**为什么不用 `git commit`**：`commit-tree` 是底层 plumbing 命令，它只创建 commit 对象而不更新 ref。这样 ghost commit 不会出现在 `git log` 中，对用户完全透明。

**大文件与大目录策略**：Ghost Commit 配置了合理的默认阈值（单文件 10MiB、目录 200 个文件），超过阈值的 untracked 文件不纳入快照。同时硬编码排除 `node_modules`、`.venv`、`__pycache__` 等常见大目录。这些文件在恢复时作为"已存在"保留，不会被删除。

**恢复流程**：

1. 捕获当前 untracked 文件列表
2. `git restore --source <ghost-commit> --worktree` 恢复工作树
3. `remove_new_untracked` 删除快照后新增的 untracked 文件，但保留快照前就存在的 untracked 文件

恢复时有意使用 `--worktree` 而不使用 `--staged`，保留用户的 staged changes。源码注释明确说明："Data safety > cleanliness"。

### 2.4 Patch 应用系统

> 源码：`codex-rs/git-utils/src/apply.rs`

`apply_git_patch` 封装了 `git apply --3way`，核心能力包括：

**Preflight 模式**：使用 `git apply --check` 做干运行，不修改工作树，只返回哪些路径会成功、跳过或冲突。Codex 在实际应用 patch 前先用 preflight 检查可行性。

**输出解析**：从 VS Code 的 TypeScript 实现移植了一套完整的 `git apply` 输出解析器（约 20 种正则表达式），覆盖了几乎所有可能的 git apply 输出格式：clean apply、conflict、reject、binary patch 等场景。解析结果分为三类路径：`applied_paths`、`skipped_paths`、`conflicted_paths`。

**路径提取**：`extract_paths_from_patch` 从 unified diff 的 `diff --git a/... b/...` 行中提取涉及的文件路径，处理了引号包裹和 C 风格转义的边界情况。

### 2.5 仓库信息查询

> 源码：`codex-rs/git-utils/src/info.rs`

info 模块是唯一的异步模块，所有 git 命令通过 `tokio::process::Command` 执行，并设置了 5 秒超时（`GIT_COMMAND_TIMEOUT`）。

`collect_git_info` 是信息收集的入口，它通过 `tokio::join!` 并行执行三个 git 命令：获取 HEAD hash、获取分支名、获取 remote URL。

`git_diff_to_remote` 的实现比较复杂：它构建从当前分支到默认分支的"祖先链"，然后在每个分支上查找是否存在远程对应版本，计算距离，找到距离最近的远程 commit SHA，最终生成与该 SHA 的 diff。这个 diff 包含 tracked 文件的变更和 untracked 文件（通过 `git diff --no-index /dev/null <file>` 生成）。

`resolve_root_git_project_for_trust` 通过文件系统遍历（而非 git 命令）查找 `.git` 入口，支持 worktree 场景：当 `.git` 是文件时，解析其中的 `gitdir:` 指向，回溯到主仓库根目录。

---

## 三、Commit 归因系统

> 源码：`codex-rs/core/src/commit_attribution.rs`（约 34 行）

这是整个代码库中最小的模块之一，职责单一：在 Codex 生成的 commit 中添加 `Co-authored-by` trailer。

设计要点：

- 默认归因为 `Codex <noreply@openai.com>`
- 用户可通过配置覆盖归因信息，传入空字符串则不添加归因
- 输出的是一段指令文本（`commit_message_trailer_instruction`），会被注入到 Agent 的 prompt 中，指导 LLM 在编写 commit message 时自动添加 trailer
- trailer 的去重和格式由 prompt 指令控制，而非代码强制

这个设计将归因逻辑放在了 prompt 层而非工具层，因为 commit message 由 LLM 生成。通过 prompt 注入比在工具执行后修改 commit message 更自然，也更不容易破坏 LLM 生成的 message 结构。

---

## 四、文件监视系统

> 源码：`codex-rs/core/src/file_watcher.rs`（约 580 行）

### 4.1 多订阅者架构

FileWatcher 支持多个独立订阅者，每个订阅者有自己关注的路径集合和独立的事件接收通道：

```text
notify::RecommendedWatcher
    │
    │ 原始文件系统事件
    ↓
spawn_event_loop ─── 异步事件循环
    │
    │ 路由到匹配的订阅者
    ↓
┌─────────────┐  ┌─────────────┐  ┌─────────────┐
│ Subscriber A │  │ Subscriber B │  │ Subscriber C │
│ (MCP server) │  │ (上下文更新) │  │ (配置热加载) │
└─────────────┘  └─────────────┘  └─────────────┘
```

### 4.2 引用计数与模式升级

当多个订阅者关注同一目录但递归模式不同时（一个 recursive、一个 non-recursive），系统自动升级为 recursive 模式。通过 `PathWatchCounts` 分别记录两种模式的引用计数：

- 引用计数归零时自动取消 watch
- recursive 优先级高于 non-recursive（只要有一个订阅者需要 recursive，就用 recursive）
- 路径不存在时跳过 watch 而不报错（路径可能稍后创建）

### 4.3 事件过滤与合并

`is_mutating_event` 只保留 Create/Modify/Remove 三类事件，忽略 Access 和 Other 事件。这避免了读取文件时触发不必要的通知。

`ThrottledWatchReceiver` 提供了时间维度的节流：在每次通知后强制等待一个 interval 时间，防止短时间内的大量事件（如 `npm install` 创建数千个文件）淹没订阅者。

### 4.4 跨平台策略

FileWatcher 基于 `notify` crate 的 `RecommendedWatcher`，它在不同平台使用不同的后端：

- macOS：FSEvents
- Linux：inotify
- Windows：ReadDirectoryChangesW

平台差异由 `notify` crate 内部处理，FileWatcher 不需要任何平台特定代码。

`platform.rs` 中的 `create_symlink` 是 git-utils 中唯一的跨平台适配点，在 Unix 上使用 `symlink`，在 Windows 上根据目标类型选择 `symlink_dir` 或 `symlink_file`。

---

## 五、设计对比与精妙之处

### 5.1 file-search 的"非 BM25"选择

标题提到了 BM25，但实际实现选择了 nucleo 模糊匹配。这个选择反映了"工具与场景匹配"的原则：BM25 适合全文搜索（文档检索、代码搜索），而文件路径搜索需要的是字符级的模糊匹配。nucleo 的增量解析能力使其特别适合用户逐步输入的场景。

### 5.2 Ghost Commit 的"不可见性"

Ghost Commit 通过 `commit-tree` 创建 detached commit，不更新任何 ref。这意味着：
- `git log` 看不到
- `git reflog` 看不到
- 只有持有 commit SHA 的代码才能引用它
- 如果丢失 SHA，commit 最终会被 GC 回收

这是"用 git 的机制做 git 不做的事"的典型案例。

### 5.3 恢复时的数据安全优先

Ghost Commit 恢复时使用 `--worktree` 不带 `--staged`，源码注释明确："数据安全 > 整洁"。即使这会留下一些 Codex 暂存的变更在 index 中，也比丢失用户的手动 stage 更安全。类似的，大文件和大目录在恢复时被保留而非删除。

### 5.4 Commit 归因的 prompt 注入策略

将归因逻辑放在 prompt 层而非工具层是一个权衡：它依赖 LLM 正确执行指令，不如代码强制可靠，但避免了在工具执行后解析和修改 commit message 的复杂性。这是一个合理的工程折衷——归因是"nice to have"而非安全关键功能。

### 5.5 info 模块的超时防御

所有 git 命令都设置了 5 秒超时。这是对大型仓库的防御性设计——git 操作可能因为仓库体积大、网络延迟等原因阻塞，超时机制防止了单个 git 命令冻结整个 Agent 循环。环境变量 `GIT_OPTIONAL_LOCKS=0` 避免了不必要的锁竞争。

---

## 六、模块间协作关系

这四个模块在 Codex CLI 的运行时中并不是孤立工作的，它们通过以下路径与其他系统联动。

### 6.1 file-search 与 TUI 的整合

TUI 层的 `FileSearchManager`（`codex-rs/tui/src/file_search.rs`）是 file-search crate 的直接消费者。当用户在聊天输入框中输入 `@` 触发文件搜索时，流程如下：

1. `ChatComposer` 检测到 `@` token 变化，发布 `AppEvent::StartFileSearch(query)`
2. `FileSearchManager` 接收事件，如果 session 不存在则创建新 session
3. 每次按键都调用 `session.update_query()`，利用增量解析实现实时搜索
4. `TuiSessionReporter` 收到搜索结果后通过 `AppEventSender` 发送 `AppEvent::FileSearchResults`
5. TUI 的 `file_search_popup` 组件渲染搜索结果列表

会话有一个 `session_token` 机制：每次创建新 session 时递增 token，确保过期的搜索结果不会覆盖当前结果。这在搜索目录变更（如 session resume 导致 CWD 变化）时特别重要。

file-search 还通过 app-server 协议暴露给 VS Code 等外部客户端，协议中定义了 `FuzzyFileSearchSessionUpdatedNotification` 等消息类型。

### 6.2 Ghost Commit 与 Undo 系统

Ghost Commit 的核心调用者是 `GhostSnapshotTask`（`codex-rs/core/src/tasks/ghost_snapshot.rs`）。它在每个 Agent turn 开始前异步执行快照创建：

1. 通过 `Readiness` gate 机制，确保快照完成后再允许工具执行（防止在快照未完成时用户触发 undo）
2. 快照在 `spawn_blocking` 中执行，避免阻塞 tokio 异步运行时
3. 如果快照超过 240 秒未完成，自动向用户发送警告，提示可能存在大文件影响快照性能
4. 快照完成后，`GhostCommit` 对象被记录为 `ResponseItem::GhostSnapshot` 存入会话历史

`tasks/undo.rs` 消费这些存储的 `GhostCommit`，调用 `restore_ghost_commit` 实现撤销。

### 6.3 FileWatcher 与上下文更新

FileWatcher 的消费者包括 skills 热加载（`skills_watcher.rs`）和 MCP server 配置监视等。以 skills 为例：

1. `FileWatcherSubscriber` 注册 skills 目录的 recursive watch
2. 当 skills 文件变更时，`Receiver.recv()` 返回变更路径列表
3. 上层代码重新扫描 skills 目录，更新可用 skills 列表

`ThrottledWatchReceiver` 在这里起到关键的防抖作用：skills 目录可能一次性写入多个文件（如 `npm install` 后），节流确保只触发一次重新扫描。

### 6.4 commit_attribution 与指令系统

`commit_attribution.rs` 的 `commit_message_trailer_instruction` 函数返回的文本被注入到 Agent 的系统指令中。具体路径：

1. 配置加载时读取 `attribution` 字段
2. 构建指令时调用 `commit_message_trailer_instruction(config_attribution)`
3. 指令文本作为 prompt 的一部分发送给 LLM
4. LLM 在生成 commit message 时遵循指令，添加 `Co-authored-by` trailer

空字符串配置（`attribution: ""`）意味着用户主动禁用归因，此时 `build_commit_message_trailer` 返回 `None`，不注入任何指令。

---

## 七、错误处理与防御策略

### 7.1 git-utils 的错误体系

`GitToolingError` 枚举覆盖了所有可能的失败场景：

| 变体 | 含义 | 典型触发 |
|------|------|---------|
| `GitCommand` | git 命令执行失败 | 权限不足、参数错误 |
| `GitOutputUtf8` | git 输出非 UTF-8 | 二进制文件路径 |
| `NotAGitRepository` | 非 git 仓库 | 在普通目录执行 git 操作 |
| `NonRelativePath` | 非相对路径 | 绝对路径作为参数 |
| `PathEscapesRepository` | 路径逃逸 | `../` 超出仓库根 |
| `Io` | 系统 I/O 错误 | 文件删除失败 |

Ghost Commit 在 `GhostSnapshotTask` 中的错误处理策略是分层的：`NotAGitRepository` 仅记录 info 日志（非 git 仓库不创建快照是正常行为），其他错误记录 warn 日志，panic 则禁用后续快照并通知用户。

### 7.2 file-search 的取消机制

搜索系统有两层取消：

- **Session 级别**：`FileSearchSession` drop 时发送 `Shutdown` 信号
- **外部取消**：通过 `cancel_flag: Arc<AtomicBool>` 支持共享取消标志

共享取消标志的设计允许一个 `cancel_flag` 同时控制多个搜索 session。测试用例 `dropping_session_does_not_cancel_siblings_with_shared_cancel_flag` 确认：drop 一个 session 不会影响共享同一 cancel_flag 的其他 session。

### 7.3 file-watcher 的生命周期管理

FileWatcher 使用 RAII 模式管理资源：

- `FileWatcherSubscriber`：drop 时自动清理所有注册路径
- `WatchRegistration`：drop 时自动取消对应的路径注册
- `WatchSender`：drop 时通过 `sender_count` 归零通知 Receiver 关闭

这种设计确保了无论订阅者如何退出（正常结束、panic、取消），文件系统 watch 都会被正确清理。测试 `receiver_closes_when_subscriber_drops` 验证了 subscriber drop 后 receiver 返回 `None`。

---

## 八、总结

这四个模块各自解决了 Codex CLI 运行时的一个基础设施问题：

| 模块 | 解决的问题 | 核心设计决策 |
|------|-----------|------------|
| file-search | "用户如何快速找到文件" | nucleo 模糊匹配 + 会话式增量搜索 |
| git-utils | "如何安全地操作 git 仓库" | 命令行 git + detached commit 快照 |
| commit attribution | "如何标记 AI 生成的 commit" | prompt 注入而非代码强制 |
| file watcher | "如何感知文件系统变化" | 多订阅者 + 引用计数 + 节流 |

它们的共同特征是"对底层能力做正确的封装"——不重新发明轮子（使用 nucleo、ignore、notify），但在封装层处理了真实场景中的边界问题（.gitignore 语义、大文件策略、取消机制、数据安全）。
