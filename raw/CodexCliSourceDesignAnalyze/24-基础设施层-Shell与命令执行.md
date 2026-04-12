---
title: Codex CLI 基础设施层 - Shell 与命令执行
type: source
tags: [AI Agent, Shell, 命令执行, 安全, PTY, Rust]
created: 2026-04-11
updated: 2026-04-11
sources: [raw/CodexCliSourceDesignAnalyze/]
related: [[Codex CLI 整体架构设计]]
confidence: high
---

# Codex CLI 基础设施层 - Shell 与命令执行深度分析

## 1. 模块总览

Shell 与命令执行系统是 Codex CLI 最底层的基础设施之一，负责检测用户 Shell 环境、构建命令、执行命令、管理伪终端（PTY）、以及拦截和提升命令权限。整个系统横跨 5 个 crate 和若干核心模块：

| 模块 | 路径 | 代码行数 | 核心职责 |
|------|------|---------|---------|
| shell-command | `codex-rs/shell-command/` | ~5,781 | 命令解析、安全判定、Shell 检测 |
| shell-escalation | `codex-rs/shell-escalation/` | ~2,215 | execve 拦截与权限提升协议 |
| core/shell | `codex-rs/core/src/shell.rs` | ~410 | Shell 抽象与路径发现 |
| core/shell_snapshot | `codex-rs/core/src/shell_snapshot.rs` | ~570 | Shell 环境快照 |
| utils/pty | `codex-rs/utils/pty/` | ~3,033 | PTY/管道进程管理 |

## 2. Shell 检测与管理

### 2.1 Shell 类型体系

`core/src/shell.rs` 定义了完整的 Shell 类型枚举：

```rust
pub enum ShellType {
    Zsh, Bash, PowerShell, Sh, Cmd,
}
```

`Shell` 结构体封装了类型、可执行路径、以及一个 `watch::Receiver` 用于接收环境快照更新：

```rust
pub struct Shell {
    pub(crate) shell_type: ShellType,
    pub(crate) shell_path: PathBuf,
    pub(crate) shell_snapshot: watch::Receiver<Option<Arc<ShellSnapshot>>>,
}
```

`shell_snapshot` 字段通过 `watch` channel 实现了异步的状态传播 -- 快照任务完成后自动通知所有持有 `Shell` 引用的消费者。

### 2.2 Shell 路径发现策略

Shell 检测的核心逻辑在 `shell_detect.rs`（两个版本：`core/src/` 和 `shell-command/src/`）。路径发现采用分层回退策略：

```text
1. 用户提供的显式路径（model 指定）
   ↓ 如果不存在
2. 系统默认 Shell（Unix: getpwuid_r 读取 passwd；Windows: PowerShell）
   ↓ 如果不匹配目标类型
3. which 查找（PATH 搜索）
   ↓ 如果找不到
4. 硬编码回退路径（如 /bin/zsh、/bin/bash）
   ↓ 如果全失败
5. 最终兜底（Unix: /bin/sh；Windows: cmd.exe）
```

Unix 下的 `get_user_shell_path()` 使用了 `getpwuid_r` 而非 `getpwuid`，原因是后者在 musl 静态链接场景下存在并发竞态风险（多线程同时访问 libc 内部缓冲区可能导致段错误）。实现中还包含缓冲区自动扩容逻辑 -- 当 `sysconf(_SC_GETPW_R_SIZE_MAX)` 返回的缓冲区不够时，会倍增重试直到成功或超过 1MB 上限。

macOS 和 Linux 的回退优先级不同：macOS 优先尝试 zsh（系统默认），Linux 优先尝试 bash。

### 2.3 命令参数构建

`Shell::derive_exec_args()` 根据类型生成命令行参数：

| Shell 类型 | login shell | 非 login shell |
|-----------|-------------|---------------|
| Zsh/Bash/Sh | `shell -lc "cmd"` | `shell -c "cmd"` |
| PowerShell | `pwsh -Command "cmd"` | `pwsh -NoProfile -Command "cmd"` |
| Cmd | `cmd /c "cmd"` | `cmd /c "cmd"` |

login shell 的 `-l` 标志会加载 `.zshrc`/`.bashrc` 等用户配置文件，确保命令在用户熟悉的环境中执行。

## 3. Shell 命令解析

### 3.1 命令解析架构

`shell-command` crate 的 `parse_command.rs` 是整个命令解析系统的核心，负责将 LLM 生成的命令转化为结构化的 `ParsedCommand`。这是一个极长的文件（2,500+ 行），处理了几乎所有常见命令的语义识别。

解析的入口是 `parse_command()`，它返回 `Vec<ParsedCommand>`。`ParsedCommand` 是在 `codex-protocol` crate 中定义的枚举，主要变体有：

- `Search { cmd, query, path }` -- 搜索操作（grep、rg、fd 等）
- `Read { cmd, name, path }` -- 文件读取（cat、head、tail、sed 等）
- `ListFiles { cmd, path }` -- 文件列表（ls、tree、rg --files 等）
- `Unknown { cmd }` -- 无法分类的命令

### 3.2 解析流程

```text
parse_command(command)
  │
  ├─ 尝试 parse_shell_lc_commands()  ← bash/zsh -lc "script" 形式
  │   │
  │   ├─ extract_bash_command() 提取 shell + script
  │   ├─ tree-sitter-bash 解析 script
  │   ├─ try_parse_word_only_commands_sequence() 验证安全性
  │   └─ 对每个命令调用 summarize_main_tokens() 分类
  │
  ├─ 尝试 extract_powershell_command() ← PowerShell -Command 形式
  │   └─ 直接返回 Unknown
  │
  └─ 通用路径
      ├─ normalize_tokens() 处理 bash -c 前缀、yes | 前缀
      ├─ split_on_connectors() 按 &&、||、;、| 分割
      └─ 对每个段调用 summarize_main_tokens()
```

### 3.3 tree-sitter 安全解析

`bash.rs` 使用 `tree-sitter-bash` 对 shell 脚本进行精确的 AST 解析。`try_parse_word_only_commands_sequence()` 定义了严格的安全边界：

**允许的节点类型**（`ALLOWED_KINDS`）：

`program`、`list`、`pipeline`、`command`、`command_name`、`word`、`string`、`string_content`、`raw_string`、`number`、`concatenation`

**允许的操作符**（`ALLOWED_PUNCT_TOKENS`）：

`&&`、`||`、`;`、`|`、引号

**拒绝的构造**包括但不限于：

- 子 shell：`(ls)`
- 重定向：`ls > out.txt`
- 命令替换：`echo $(pwd)`、`` echo `pwd` ``
- 变量展开：`echo $HOME`、`echo "${USER}"`
- 变量赋值前缀：`FOO=bar ls`
- 进程替换：`<(cmd)`

这种白名单机制确保了只有"可证明安全"的命令序列才能被自动批准，避免了解析不完整导致的安全漏洞。

### 3.4 命令分类逻辑

`summarize_main_tokens()` 是一个大型模式匹配函数，能识别数十种常见命令：

| 命令 | 分类 | 特殊处理 |
|------|------|---------|
| ls/eza/exa | ListFiles | 支持 -I、--color 等带值参数 |
| rg/rga | Search 或 ListFiles | --files 时为 ListFiles，否则为 Search |
| cat/bat/head/tail | Read | 支持 -n、-n+N 等行号参数 |
| sed -n Np | Read | 验证行号格式 `\d+(,\d+)?p` |
| find | Search 或 ListFiles | -name 时为 Search，否则为 ListFiles |
| python -c | ListFiles 或 Unknown | 检测 os.walk/glob 等文件遍历模式 |

还实现了管道感知的简化逻辑：

- `rg --files | head -n 50` 提取为 `ListFiles`（只保留主命令）
- `cat file | sed -n '1,200p'` 提取为 `Read`
- `printf "..." ; cat file` 过滤掉 printf 前缀
- `true && rg --files` 过滤掉 true

### 3.5 PowerShell 解析

Windows 平台使用独立的 PowerShell AST 解析器（`powershell_parser.rs`），能识别 PowerShell 的管道、命令模式等。`powershell.rs` 负责提取 `-Command`/`-c` 后的脚本体，并自动注入 UTF-8 输出前缀：

```rust
pub const UTF8_OUTPUT_PREFIX: &str =
    "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;\n";
```

这解决了 Windows PowerShell 默认使用系统编码导致的中文乱码问题。

## 4. 命令安全判定

### 4.1 安全体系架构

命令安全分为三层判定：

```text
is_known_safe_command(command)
  │
  ├─ Windows 平台: is_safe_command_windows()
  │   └─ PowerShell AST 解析 → 白名单验证
  │
  ├─ is_safe_to_call_with_exec(command)
  │   └─ Unix 标准安全判定
  │
  └─ bash -lc 脚本解析
      └─ tree-sitter 解析 → 每个子命令逐一判定

command_might_be_dangerous(command)
  │
  ├─ Windows 平台: is_dangerous_command_windows()
  │
  ├─ is_dangerous_to_call_with_exec(command)
  │   └─ rm -f/rf、sudo 递归检查
  │
  └─ bash -lc 脚本解析
      └─ 任一子命令危险即为危险
```

### 4.2 安全命令白名单

`is_safe_to_call_with_exec()` 使用严格匹配：

**无条件安全**：cat、cd、cut、echo、expr、false、grep、head、id、ls、nl、pwd、rev、seq、stat、tail、tr、true、uname、uniq、wc、which、whoami

**条件安全**：

- `base64` -- 排除 `-o`/`--output`（可能写文件）
- `find` -- 排除 `-exec`/`-delete`/`-fprint`（可能执行或写入）
- `rg` -- 排除 `--pre`/`--search-zip`（可能执行外部程序）
- `git status/log/diff/show` -- 排除 `--output`/`--exec`/`--ext-diff`，排除危险全局选项
- `git branch` -- 仅允许 `--list`/`--show-current`/`-a` 等只读标志
- `sed -n Np` -- 仅允许严格的行号格式

**Git 全局选项安全检查**特别值得注意。`-c`/`--config-env`/`--git-dir`/`--work-tree`/`--exec-path`/`--namespace`/`--super-prefix` 这些全局选项可以改变 Git 的配置查找路径或执行行为，被攻击者利用来执行任意代码。因此所有包含这些选项的 Git 命令都不被自动批准。

### 4.3 危险命令检测

`is_dangerous_to_call_with_exec()` 当前检测范围较小：

- `rm -f`/`rm -rf` -- 强制删除
- `sudo <cmd>` -- 递归检查子命令是否危险

这是最小化的危险判定。更多的安全保障来自"非白名单即需确认"的设计：不在安全白名单中的命令都需要用户显式批准。

### 4.4 Windows 安全模型

Windows 采用更保守的策略。`is_safe_command_windows()` 只接受 PowerShell 调用，且只允许以下 cmdlet：

`echo`、`Write-Output`、`Write-Host`、`dir`/`ls`/`Get-ChildItem`、`cat`/`Get-Content`、`Select-String`、`Measure-Object`、`Get-Location`、`Test-Path`、`Resolve-Path`、`Select-Object`、`Get-Item`、`git`（只读子命令）、`rg`（安全选项）

显式拒绝：`Set-Content`、`Add-Content`、`Out-File`、`New-Item`、`Remove-Item`、`Move-Item`、`Copy-Item`、`Start-Process`、`Stop-Process`。即使在管道或嵌套表达式中出现这些 cmdlet 也会被拦截。

## 5. Shell 环境快照

### 5.1 快照的作用

`ShellSnapshot` 捕获用户 Shell 环境的完整状态（函数、别名、选项、环境变量），存储为可 source 的脚本文件。这些快照用于在沙箱环境中复现用户的 Shell 配置，确保命令在一致的环境中执行。

### 5.2 快照内容

快照文件是一个 Shell 脚本，包含以下段落：

```text
# Snapshot file
# Unset all aliases to avoid conflicts with functions
unalias -a 2>/dev/null || true
# Functions
[所有已定义函数的文本]
# setopts N
[所有 shell 选项]
# aliases N
[所有别名的定义命令]
# exports N
[所有环境变量的 export 语句]
```

每种 Shell 类型（zsh、bash、sh）有独立的快照脚本。zsh 脚本会先 source `$ZDOTDIR/.zshrc`（如果存在），bash 会 source `$HOME/.bashrc`（当 `BASH_ENV` 未设置时）。

### 5.3 快照流程

```text
ShellSnapshot::start_snapshotting()
  │
  ├─ 创建 watch channel
  ├─ 启动异步快照任务
  │   │
  │   ├─ 生成快照脚本（zsh/bash/sh 各不同）
  │   ├─ 执行 login shell 获取输出
  │   ├─ strip_snapshot_preamble() 提取 "# Snapshot file" 之后的内容
  │   ├─ validate_snapshot() -- source 快照文件验证无错误
  │   ├─ 原子重命名 temp → 最终路径
  │   └─ 通过 watch channel 发送 Arc<ShellSnapshot>
  │
  └─ 清理过期快照（3 天保留期）
```

关键设计决策：

- 快照文件使用 `session_id.timestamp.extension` 命名，避免并发冲突
- 先写入临时文件，验证通过后原子重命名
- 验证步骤 source 快照文件，确保内容可被 Shell 无错加载
- 快照对象 `Drop` 时自动删除文件
- `EXCLUDED_EXPORT_VARS` 排除了 `PWD` 和 `OLDPWD`，避免快照覆盖当前工作目录

## 6. Shell 权限提升

### 6.1 设计动机

在沙箱环境中，某些命令需要在沙箱外执行（如需要完整文件系统访问的工具）。`shell-escalation` 实现了一个精巧的 execve 拦截协议，允许沙箱内的 Shell 子进程将特定的 `exec()` 调用"提升"到父进程执行。

### 6.2 架构概览

```text
┌─────────────────────────────────────────────────┐
│ EscalateServer（父进程侧）                       │
│                                                   │
│  ┌─────────────┐   ┌──────────────────────────┐  │
│  │ escalate_task│   │ EscalationPolicy         │  │
│  │ (接收请求)   │──│ (决定 Run/Escalate/Deny) │  │
│  └─────────────┘   └──────────────────────────┘  │
│         │                                         │
│         │ EscalateAction::Escalate                │
│         ↓                                         │
│  ┌─────────────────────────────────────────────┐  │
│  │ ShellCommandExecutor.prepare_escalated_exec  │  │
│  │ (准备沙箱外执行的命令)                        │  │
│  └─────────────────────────────────────────────┘  │
└─────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────┐
│ Shell（沙箱内）                                   │
│   │                                               │
│   │ exec("some_command")                          │
│   ↓                                               │
│ ExecveWrapper（拦截 exec）                         │
│   │                                               │
│   │ 通过 CODEX_ESCALATE_SOCKET 发送 EscalateRequest│
│   │ 等待 EscalateResponse                         │
│   │                                               │
│   ├─ Run → 直接 execv()                           │
│   ├─ Escalate → 转发 stdio fd，等待 exit code     │
│   └─ Deny → 退出码 1                              │
└─────────────────────────────────────────────────┘
```

### 6.3 通信协议

协议使用 Unix Domain Socket，分为两层：

**第一层（Datagram，握手）**：execve wrapper 通过继承的 `CODEX_ESCALATE_SOCKET` fd 发送一个字节握手 + 一个 stream socket fd。这个设计允许服务器为每个请求创建独立的通信通道，从而支持并发处理多个提升请求。

**第二层（Stream，请求/响应）**：

```text
Client → Server:  EscalateRequest { file, argv, workdir, env }
Server → Client:  EscalateResponse { action: Run | Escalate | Deny }

如果 Escalate:
  Client → Server:  SuperExecMessage { fds: [stdin, stdout, stderr] } + 实际 fd
  Server → Client:  SuperExecResult { exit_code }
```

`EscalateRequest` 包含完整的执行上下文（可执行文件路径、参数、工作目录、环境变量），使得服务器可以在完全不同的环境中重新执行命令。

### 6.4 EscalationPolicy

权限提升策略是一个 async trait：

```rust
pub trait EscalationPolicy: Send + Sync {
    async fn determine_action(
        &self,
        file: &AbsolutePathBuf,
        argv: &[String],
        workdir: &AbsolutePathBuf,
    ) -> Result<EscalationDecision>;
}
```

决策结果有三种：

- `Run` -- 允许在沙箱内直接执行
- `Escalate(EscalationExecution)` -- 提升到沙箱外执行
  - `Unsandboxed` -- 完全脱离沙箱
  - `TurnDefault` -- 使用当前 turn 的沙箱配置
  - `Permissions(EscalationPermissions)` -- 使用指定的权限配置
- `Deny { reason }` -- 拒绝执行

### 6.5 fd 传递与 stdio 重定向

当决定提升时，execve wrapper 复制 stdin/stdout/stderr 的 fd 并通过 `SCM_RIGHTS` 发送给服务器。服务器在 `pre_exec` 回调中用 `dup2()` 将接收到的 fd 映射到子进程的标准 I/O。代码中特别处理了 fd 号重叠的情况（接收到的 fd 恰好等于目标 fd），测试用例验证了这种边界条件。

### 6.6 Socket 封装

`socket.rs` 实现了完整的异步 Unix socket 封装：

- `AsyncSocket` -- 基于 `SOCK_STREAM` 的帧协议（length-prefix + payload + SCM_RIGHTS）
- `AsyncDatagramSocket` -- 基于 `SOCK_DGRAM` 的数据报协议

帧协议使用 4 字节小端长度前缀，有效载荷使用 JSON 序列化。fd 传递使用 `SCM_RIGHTS` 控制消息，每条消息最多 16 个 fd。接收端在读取帧头时捕获 fd，后续只读取载荷数据。

### 6.7 Stopwatch 计时器

`stopwatch.rs` 实现了一个可暂停的计时器，用于命令执行超时控制。它支持：

- `cancellation_token()` -- 生成一个在超时后自动取消的 `CancellationToken`
- `pause_for(fut)` -- 暂停计时直到 future 完成（用于等待用户确认时不计入超时）
- 引用计数的暂停/恢复 -- 嵌套暂停只在外层恢复后继续计时

## 7. PTY 管理

### 7.1 进程管理架构

`utils/pty` 提供两种进程创建方式：

| 方式 | 函数 | 适用场景 |
|------|------|---------|
| PTY | `spawn_pty_process()` | 交互式命令（需要终端特性） |
| Pipe | `spawn_pipe_process()` | 非交互式命令（标准 I/O 管道） |

两者都返回统一的 `SpawnedProcess` 结构：

```rust
pub struct SpawnedProcess {
    pub session: ProcessHandle,         // 控制句柄
    pub stdout_rx: mpsc::Receiver<Vec<u8>>,  // 标准输出
    pub stderr_rx: mpsc::Receiver<Vec<u8>>,  // 标准错误
    pub exit_rx: oneshot::Receiver<i32>,     // 退出码
}
```

### 7.2 ProcessHandle 生命周期

`ProcessHandle` 管理进程的完整生命周期：

```text
创建 → 运行中 → 请求终止(request_terminate) → 终止(terminate) → Drop
```

核心字段：

- `writer_tx` -- stdin 写入通道
- `killer` -- 进程终止器（`ChildTerminator` trait）
- `exit_status` -- 退出状态（AtomicBool，无锁读取）
- `exit_code` -- 退出码（Mutex 保护）
- `_pty_handles` -- PTY master/slave 句柄（保持存活以防止 slave 关闭导致进程收到信号）

关键方法：

- `resize()` -- 通过 ioctl `TIOCSWINSZ` 调整 PTY 大小
- `close_stdin()` -- 关闭 stdin 通道（触发 EOF）
- `request_terminate()` -- 终止进程但保留 reader/writer 任务（可继续读取输出）
- `terminate()` -- 终止进程并 abort 所有辅助任务

`Drop` 实现自动调用 `terminate()`，确保进程不会泄漏。

### 7.3 PTY 进程创建

Unix 下 PTY 创建有两条路径：

**标准路径**（`spawn_process_portable`）：使用 `portable-pty` crate 的跨平台 API。创建 PTY pair，通过 `CommandBuilder` 配置环境变量和参数，slave 端 spawn 命令。

**保留 fd 路径**（`spawn_process_preserving_fds`）：当需要继承特定 fd（如 escalation socket）时使用。直接调用 `libc::openpty()` 创建 PTY，在 `pre_exec` 中手动完成：

1. 重置信号处理函数为 SIG_DFL
2. 清空信号掩码
3. `setsid()` 创建新会话
4. `ioctl(TIOCSCTTY)` 设置控制终端
5. `close_inherited_fds_except()` 关闭非保留的 fd

`close_inherited_fds_except()` 遍历 `/dev/fd` 目录，关闭所有不在保留列表中且未设置 `FD_CLOEXEC` 的 fd。跳过 `FD_CLOEXEC` 的 fd 是因为 `std::process` 内部使用它们报告 spawn 错误。

### 7.4 进程组管理

`process_group.rs` 提供了跨平台的进程组管理：

- `set_process_group()` -- `setpgid(0, 0)` 使子进程成为新的进程组 leader
- `detach_from_tty()` -- `setsid()` 创建新会话，失败时回退到 `setpgid`
- `kill_process_group(pgid)` -- `killpg(pgid, SIGKILL)` 杀死整个进程组
- `terminate_process_group(pgid)` -- `killpg(pgid, SIGTERM)` 优雅终止
- `set_parent_death_signal()` -- Linux 专用，通过 `prctl(PR_SET_PDEATHSIG, SIGTERM)` 使子进程在父进程退出时自动收到 SIGTERM

这些机制确保 Codex CLI 退出时能可靠地清理所有子进程（包括子进程创建的孙进程）。

### 7.5 管道进程创建

Pipe 模式使用 `tokio::process::Command`，在 `pre_exec` 中执行：

1. `detach_from_tty()` -- 脱离控制终端
2. `set_parent_death_signal()` -- Linux 上设置父死亡信号
3. `close_inherited_fds_except()` -- 关闭继承的 fd

Pipe 模式将 stdout 和 stderr 分为独立的 channel，而 PTY 模式只有一个合并的 stdout channel（PTY 的 stdout/stderr 共享同一个 slave fd）。

### 7.6 跨平台 PTY 支持

Windows 平台使用自定义的 ConPTY 实现（`utils/pty/src/win/`），包括：

- `conpty.rs` -- Windows ConPTY API 封装
- `psuedocon.rs` -- Pseudo Console 管理
- `procthreadattr.rs` -- 进程线程属性

Windows 进程终止使用 `OpenProcess(PROCESS_TERMINATE)` + `TerminateProcess()`。

## 8. 设计精要

### 8.1 白名单优于黑名单

命令安全判定采用了"非白名单即需确认"的模型。安全命令需要逐一验证参数安全性，而不是简单地黑名单危险命令。例如 `git status` 是安全的，但 `git -c core.pager=cat status` 不是，因为 `-c` 可以改变 Git 的行为。

### 8.2 execve 拦截的精妙设计

Shell 权限提升系统的核心洞察是：通过 LD_PRELOAD 或类似机制拦截 Shell 的 `exec()` 调用，可以在不修改 Shell 本身的情况下控制命令执行。Datagram 握手 + Stream 通信的双层设计既支持并发（每个请求独立 stream），又保持了 fd 继承的简洁性（datagram fd 通过 exec 继承）。

### 8.3 快照验证机制

Shell 快照不仅在生成后写入文件，还会实际 source 该文件验证无错误。这种"验证后使用"的模式避免了损坏的快照导致后续命令执行异常。原子重命名（write-to-temp + rename）确保其他进程不会读到不完整的快照。

### 8.4 进程清理的防御性设计

进程管理中处处体现了防御性：`kill_on_drop(true)`、`Drop` 中调用 `terminate()`、进程组级别的 kill 而非单个 PID、Linux 上的 parent death signal。这些机制叠加在一起，确保无论 Codex CLI 如何退出（正常、crash、被 kill），子进程都能被清理。
