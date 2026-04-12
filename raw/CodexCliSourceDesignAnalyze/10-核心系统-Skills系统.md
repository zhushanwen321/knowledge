# 10 - 核心系统 - Skills 系统

## 概述

Skills 系统是 Codex CLI 的指令扩展机制，允许用户通过本地文件系统上的 `SKILL.md` 文件为 Agent 注入领域专用的知识、工作流和工具依赖。系统分布在三个层面：`codex-rs/skills`（约 186 行，公共定义与系统 Skill 安装）、`codex-rs/core-skills`（约 5,243 行，核心加载/渲染/注入逻辑）、`codex-rs/core/src/skills.rs`（核心层胶水代码）。关联模块还包括 `instructions`（指令序列化）和 `collaboration-mode-templates`（协作模式模板）。

Skills 系统的设计哲学是"渐进式披露"（Progressive Disclosure）：Skill 的元数据（名称+描述）始终在上下文中，但完整指令体只在 Skill 被触发后才加载，捆绑资源（scripts/references/assets）则按需读取。这种三级加载策略有效控制了上下文窗口的占用。

## 架构总览

```text
                    配置层 (ConfigLayerStack)
                          |
             +------------+------------+
             |            |            |
         Project       User        System
         (Repo)      (User)      (Admin)
             |            |            |
    .agents/skills/  ~/skills/   /etc/codex/skills/
             |            |            |
             +------+-----+------+----+
                    |            |
            +---------------+   +------------------+
            | skill_roots() |   | System Skills    |
            |               |   | (嵌入二进制缓存)  |
            +---------------+   +------------------+
                    |
            +---------------+
            |   Loader      | -- 递归扫描 SKILL.md
            +---------------+
                    |
            +---------------+
            | SkillsManager | -- 缓存 + 过滤 + 去重
            +---------------+
                    |
            +---------------+
            | SkillLoadOutcome |
            +---------------+
                    |
           +--------+--------+
           |        |        |
     render()  injection  invocation_utils
     (system    (显式触发  (隐式触发
      prompt     注入)      检测)
      渲染)
```

源码路径：
- `codex-rs/skills/src/lib.rs` - 系统 Skill 安装与缓存
- `codex-rs/core-skills/src/model.rs` - Skill 数据模型
- `codex-rs/core-skills/src/loader.rs` - Skill 发现与解析
- `codex-rs/core-skills/src/manager.rs` - Skills 管理器（缓存+过滤）
- `codex-rs/core-skills/src/injection.rs` - 显式触发检测与注入
- `codex-rs/core-skills/src/render.rs` - System Prompt 渲染
- `codex-rs/core-skills/src/invocation_utils.rs` - 隐式触发检测
- `codex-rs/core-skills/src/config_rules.rs` - 启用/禁用规则
- `codex-rs/core-skills/src/remote.rs` - 远程 Skill API
- `codex-rs/core-skills/src/env_var_dependencies.rs` - 环境变量依赖
- `codex-rs/instructions/src/` - 指令序列化
- `codex-rs/collaboration-mode-templates/` - 协作模式模板

## Skill 数据模型

### 核心结构

Skill 的数据模型定义在 `core-skills/src/model.rs`，核心结构是 `SkillMetadata`：

```rust
pub struct SkillMetadata {
    pub name: String,                     // Skill 名称（最多 64 字符）
    pub description: String,              // 描述（最多 1024 字符）
    pub short_description: Option<String>,
    pub interface: Option<SkillInterface>, // UI 展示元数据
    pub dependencies: Option<SkillDependencies>, // 工具依赖声明
    pub policy: Option<SkillPolicy>,       // 执行策略
    pub path_to_skills_md: PathBuf,        // SKILL.md 文件绝对路径
    pub scope: SkillScope,                 // 作用域
}
```

这个模型只包含元数据，不包含 Skill 的指令体（即 SKILL.md 的 Markdown 部分）。指令体在 Skill 被触发时才从磁盘读取，这是渐进式披露的关键设计。

### 作用域体系

Skill 有四个作用域，决定了发现路径和优先级：

| 作用域 | 来源路径 | 优先级 | 说明 |
|--------|---------|--------|------|
| **Repo** | `.agents/skills/` | 最高 | 项目级别，跟随 Git 仓库 |
| **User** | `~/skills/` + `$CODEX_HOME/skills/` | 中 | 用户级别，跨项目共享 |
| **System** | `$CODEX_HOME/skills/.system/` | 低 | 内置系统 Skill，嵌入二进制 |
| **Admin** | `/etc/codex/skills/` | 最低 | 管理员级别，系统级部署 |

同名 Skill 按作用域优先级去重：Repo > User > System > Admin。

### 依赖声明

`SkillDependencies` 声明 Skill 运行所需的外部工具：

```rust
pub struct SkillToolDependency {
    pub r#type: String,         // 依赖类型：mcp / env_var
    pub value: String,          // 依赖标识
    pub description: Option<String>,
    pub transport: Option<String>, // MCP 传输方式
    pub command: Option<String>,   // stdio 命令
    pub url: Option<String>,       // HTTP URL
}
```

系统支持两种依赖类型：
- `mcp` - MCP 服务器依赖，系统可自动安装缺失的 MCP 服务器
- `env_var` - 环境变量依赖，缺失时会弹窗向用户请求输入

### 策略控制

`SkillPolicy` 控制 Skill 的行为约束：

```rust
pub struct SkillPolicy {
    pub allow_implicit_invocation: Option<bool>, // 是否允许隐式触发（默认 true）
    pub products: Vec<Product>,                  // 产品限制（Codex/ChatGPT 等）
}
```

`products` 字段实现了产品级别的门控，让同一个 Skill 可以限制只在特定产品中可用。

### 接口元数据

`SkillInterface` 为 UI 展示提供额外信息，定义在 `agents/openai.yaml` 中：

```yaml
interface:
  display_name: "Skill Creator"
  short_description: "Create or update a skill"
  icon_small: "./assets/skill-creator-small.svg"
  icon_large: "./assets/skill-creator.png"
  brand_color: "#FF5733"
  default_prompt: "Create a new skill for..."
```

这些字段用于 Skill 选择器 UI 的展示，不影响 Skill 的执行逻辑。

## Skill 文件格式

### SKILL.md 结构

每个 Skill 的核心是一个 `SKILL.md` 文件，遵循 YAML + Markdown 的混合格式：

```markdown
---
name: skill-creator
description: Guide for creating effective skills. This skill should be used when users want to create a new skill...
metadata:
  short-description: Create or update a skill
---

# Skill Creator

This skill provides guidance for creating effective skills.

## About Skills
...
```

YAML frontmatter 是唯一始终在上下文中的部分，其中的 `name` 和 `description` 是 Skill 触发的核心依据。description 的质量直接决定了 Skill 何时被触发 -- 系统将其描述为"primary triggering mechanism"。

### 目录结构规范

Skill 的标准目录结构：

```text
skill-name/
  ├── SKILL.md          (必需，指令主体)
  ├── agents/
  │   └── openai.yaml   (推荐，UI 元数据)
  ├── scripts/          (可选，可执行脚本)
  ├── references/       (可选，参考文档)
  └── assets/           (可选，输出资源)
```

### 元数据文件

`agents/openai.yaml` 存放 UI 元数据，与 SKILL.md 分离的设计让加载链路更清晰：元数据在发现阶段解析，而指令体只在触发时读取。

## Skill 发现与加载

### 发现链路

Skill 的发现从 `loader.rs` 的 `skill_roots()` 函数开始，沿配置层栈构建搜索根目录列表：

1. 遍历 `ConfigLayerStack` 中的每一层配置
2. Project 层 -> `.agents/skills/` (Repo 作用域)
3. User 层 -> `$CODEX_HOME/skills/` + `~/.agents/skills/` (User 作用域) + 系统 Skill 缓存
4. System 层 -> `/etc/codex/skills/` (Admin 作用域)
5. 沿 cwd 向上查找 `.agents/skills/` 直到项目根目录
6. 去重后返回所有搜索根

### 目录扫描

`discover_skills_under_root()` 对每个根目录执行 BFS 扫描：

- 最大深度 6 层（`MAX_SCAN_DEPTH`）
- 每个根最多扫描 2000 个目录（`MAX_SKILLS_DIRS_PER_ROOT`）
- 跳过以 `.` 开头的隐藏目录/文件
- 对 Repo/User/Admin 作用域跟随符号链接
- System 作用域不跟随符号链接（因为由 Codex 自身写入）

扫描到 `SKILL.md` 文件后，调用 `parse_skill_file()` 解析。

### 解析过程

`parse_skill_file()` 的解析流程：

1. 读取文件内容
2. 提取 YAML frontmatter（`---` 分隔）
3. 反序列化为 `SkillFrontmatter`（name + description + metadata）
4. 加载关联的 `agents/openai.yaml` 元数据文件
5. 校验字段长度限制（name 64 字符、description 1024 字符等）
6. 路径规范化（canonicalize）

名称解析的优先级：frontmatter 中的 name 字段 > 父目录名 > "skill" 默认值。如果 Skill 来自 Plugin，名称会加上命名空间前缀（`plugin-name:skill-name`）。

### 系统 Skill 安装

`skills/src/lib.rs` 中的 `install_system_skills()` 将嵌入在二进制文件中的系统 Skill 解压到 `$CODEX_HOME/skills/.system/`：

- 使用 `include_dir!` 宏在编译时嵌入 `assets/samples/` 目录
- 通过 marker 文件（指纹校验）避免重复安装
- 指纹由所有嵌入文件的路径和内容的哈希组成
- `bundled_skills_enabled` 配置为 false 时会卸载系统 Skill

### 加载结果

`SkillLoadOutcome` 封装了加载的完整结果：

```rust
pub struct SkillLoadOutcome {
    pub skills: Vec<SkillMetadata>,
    pub errors: Vec<SkillError>,
    pub disabled_paths: HashSet<PathBuf>,
    implicit_skills_by_scripts_dir: Arc<HashMap<PathBuf, SkillMetadata>>,
    implicit_skills_by_doc_path: Arc<HashMap<PathBuf, SkillMetadata>>,
}
```

其中两个隐式索引（`by_scripts_dir` 和 `by_doc_path`）用于隐式触发检测，在加载阶段预先构建。

### SkillsManager 缓存

`SkillsManager` 维护两层缓存：

- `cache_by_cwd` - 按 cwd 索引，用于 `skills_for_cwd()` 路径
- `cache_by_config` - 按配置状态索引，用于 `skills_for_config()` 路径

配置缓存的 key 包含 skill roots 和配置规则，确保 role/session 级别的 Skill 覆盖不会跨会话泄漏。这是一个关键设计：共享同一目录的不同会话可能有不同的 Skill 集合，因为它们的配置层不同。

## Skill 触发机制

Skills 系统支持三种触发方式，形成了一个由显式到隐式的完整触发光谱。

### 方式一：显式提及触发

用户在输入中通过 `$skill-name` 语法提及 Skill 名称，或通过结构化的 `UserInput::Skill` 选择 Skill。

检测逻辑在 `injection.rs` 的 `collect_explicit_skill_mentions()` 中：

1. 优先处理结构化的 `UserInput::Skill` 输入（按路径精确匹配）
2. 扫描文本输入中的 `$skill-name` 标记
3. 支持链接语法 `[$name](skill://path/to/SKILL.md)` 实现精确路径匹配
4. 纯名称匹配只在名称唯一时生效（避免歧义）
5. 去重并保持 Skill 的原始排序

文本解析的细节值得注意：系统过滤掉了常见的环境变量名（`$PATH`、`$HOME` 等），避免误触发。名称字符限制在 `[a-zA-Z0-9_-:]` 范围内。

### 方式二：隐式命令触发

当 Agent 执行 shell 命令时，系统检测命令是否涉及某个 Skill 的 scripts 目录或 SKILL.md 文件。

检测逻辑在 `invocation_utils.rs` 的 `detect_implicit_skill_invocation_for_command()` 中：

- **脚本执行检测**：识别 `python`、`bash`、`node` 等 10 种运行器和 `.py`、`.sh`、`.js` 等 7 种脚本扩展名，匹配脚本路径是否在 Skill 的 `scripts/` 目录下
- **文件读取检测**：识别 `cat`、`sed`、`head` 等 8 种读取命令，匹配文件路径是否指向 SKILL.md

隐式触发需要 Skill 的 `allow_implicit_invocation` 策略为 true（默认值）。每个隐式触发只会记录一次，避免重复的遥测和日志。

### 方式三：自动匹配（LLM 自主判断）

系统 Prompt 中列出了所有可用 Skill 的名称、描述和路径（通过 `render_skills_section()` 生成），LLM 可以根据用户意图自主判断是否使用某个 Skill。

这是最灵活的触发方式，完全依赖 LLM 的理解能力，但 system prompt 中给出了明确的触发规则指引。

## 指令注入流程

Skill 被触发后，完整的注入流程在 `core/src/codex.rs` 中串联：

1. 从 TurnContext 获取 `SkillLoadOutcome`
2. 调用 `collect_explicit_skill_mentions()` 收集显式提及的 Skill
3. 收集 Skill 的环境变量依赖并解析（`collect_env_var_dependencies` + `resolve_skill_dependencies_for_turn`）
4. 检测并安装缺失的 MCP 依赖（`maybe_prompt_and_install_mcp_dependencies`）
5. 调用 `build_skill_injections()` 读取 SKILL.md 内容并构建注入项
6. 注入项作为 `ResponseItem::Message` 添加到上下文中

每个被触发的 Skill 都会从磁盘读取完整的 SKILL.md 内容，包装在 `<skill>...</skill>` 标签中注入。标签结构为：

```text
<skill>
<name>skill-creator</name>
<path>/path/to/SKILL.md</path>
[SKILL.md 完整内容]
</skill>
```

### System Prompt 渲染

`render_skills_section()` 在 system prompt 中生成 Skill 概览，包含两部分：

**Available skills 列表**：每个 Skill 一行（名称 + 描述 + 文件路径）

**How to use skills 指南**：定义了 Skill 的使用规则：
- 发现规则：列表是当前会话的可用 Skill
- 触发规则：用户提及 `$SkillName` 或任务匹配描述时必须使用
- 渐进式披露：先读 SKILL.md，按需加载 references，优先运行 scripts
- 多 Skill 协调：选择最小覆盖集，声明使用顺序
- 上下文卫生：保持精简，避免深度引用追踪
- 安全回退：无法干净应用时说明问题并回退

这段指南被包裹在 `SKILLS_INSTRUCTIONS_OPEN_TAG` 和 `SKILLS_INSTRUCTIONS_CLOSE_TAG` 之间，便于系统识别和过滤。

## 配置规则

`config_rules.rs` 实现了 Skill 的启用/禁用配置：

```toml
# 在用户配置中
[skills]
  [skills.bundled]
  enabled = true      # 是否启用内置 Skill

  [[skills.config]]
  name = "skill-name"  # 按名称禁用
  enabled = false

  [[skills.config]]
  path = "/path/to/skill"  # 按路径禁用
  enabled = false
```

规则按配置层顺序应用，后出现的规则覆盖先前的。支持按名称和按路径两种选择器，不能同时使用。

## 协作模式模板

`collaboration-mode-templates` crate 提供了四种预设的协作模式，通过 `<collaboration_mode>` 标签切换：

| 模式 | 核心行为 | 适用场景 |
|------|---------|---------|
| **Default** | 标准模式，根据 request_user_input 可用性调整提问行为 | 通用 |
| **Plan** | 三阶段规划模式，只允许非变更操作，产出 `<proposed_plan>` | 复杂任务规划 |
| **Execute** | 自主执行模式，缺失信息时做合理假设而非提问 | 明确任务的快速执行 |
| **Pair Programming** | 结对编程模式，小步前进，频繁对齐 | 实时协作开发 |

协作模式与 Skills 系统是互补关系：Skill 提供领域知识和工具，协作模式控制 Agent 的行为风格。两者都通过指令注入到上下文中。

Plan 模式设计了严格的状态隔离：只有收到新的 `<collaboration_mode>` 指令才切换模式，用户的意图或语气不会自动切换。这避免了用户在 Plan 模式中无意触发执行操作。

## 远程 Skill 系统

`remote.rs` 实现了远程 Skill API 客户端，支持从 ChatGPT 后端发现和下载 Skill：

- **列出远程 Skill**：按 scope（workspace-shared/all-shared/personal/example）和 product surface（chatgpt/codex/api/atlas）过滤
- **下载 Skill**：下载 zip 包并解压到 `$CODEX_HOME/skills/{id}/`
- **安全校验**：zip 路径安全检查（禁止 `..` 组件），magic bytes 校验

远程 Skill 系统目前标记为"intentionally kept around for future wiring"，尚未在活跃产品界面中使用。API 的端点命名（`/hazelnuts`）暗示这可能是一个内部代号。

## 内置 Skill 分析

系统内置了三个 Skill（通过 `include_dir!` 嵌入在二进制中）：

### skill-creator

帮助用户创建新的 Skill。这是一个元 Skill -- 用于创建其他 Skill 的 Skill。

核心能力：
- 引导用户理解 Skill 的设计原则（简洁性、自由度控制、渐进式披露）
- 提供 Skill 的标准目录结构模板
- 内置 `scripts/init_skill.py` 用于初始化 Skill 骨架
- 内置 `scripts/quick_validate.py` 用于验证 Skill 格式
- 支持 forward-testing（用子 Agent 压力测试 Skill）

### plugin-creator

帮助用户创建 Plugin 目录结构。Plugin 是比 Skill 更高层的扩展机制，一个 Plugin 可以包含多个 Skill。

核心能力：
- 创建 `.codex-plugin/plugin.json` 清单文件
- 生成 `marketplace.json` 条目
- 支持创建 skills/、hooks/、scripts/、assets/、.mcp.json、.app.json 等可选目录

### skill-installer

从 GitHub 安装远程 Skill 的工具。提供了搜索和安装 Skill 的脚本。

## 与 Claude Code Skills 的对比

| 维度 | Codex CLI Skills | Claude Code Skills |
|------|-----------------|-------------------|
| **定义方式** | `SKILL.md`（YAML frontmatter + Markdown） | `.claude/skills/` 目录下的 Markdown 文件 |
| **触发机制** | 三种：显式 `$name` 提及、隐式命令检测、LLM 自主判断 | 显式 `/skill-name` 斜杠命令 + LLM 自主判断 |
| **元数据** | 结构化 YAML frontmatter（name/description/policy/dependencies） | 自由格式 Markdown，无结构化元数据 |
| **依赖声明** | 声明式依赖（MCP 服务器、环境变量），支持自动安装 | 无声明式依赖机制 |
| **作用域** | 四级作用域（Repo/User/System/Admin），支持优先级去重 | 无正式作用域概念 |
| **缓存策略** | 双层缓存（by_cwd + by_config），避免配置泄漏 | 无缓存 |
| **热加载** | 通过 FileWatcher 支持 Skills 热加载 | 无热加载 |
| **产品门控** | 通过 `policy.products` 限制 Skill 只在特定产品可用 | 无产品门控 |
| **隐式触发** | 检测命令行操作涉及的脚本/文件路径 | 不支持隐式触发 |
| **远程 Skill** | API 客户端预留（/hazelnuts 端点） | 无远程机制 |
| **协作模式** | 独立的模板系统（Default/Plan/Execute/Pair Programming） | 无对应概念 |

Codex Skills 系统的设计更偏向企业级场景：多级作用域、声明式依赖、产品门控、管理员控制。Claude Code 的 Skills 则更轻量，侧重于用户个人的指令扩展。

## 设计精妙之处

### 渐进式披露的三级加载

Skill 信息按需加载，每一步都有明确的成本控制：
- 元数据始终在上下文中（约 100 词）
- SKILL.md body 在触发时加载（建议 < 5000 词）
- 捆绑资源按需读取（scripts 甚至可以不读入上下文直接执行）

这种设计让系统可以注册大量 Skill 而不显著增加上下文负担。

### 双层缓存防泄漏

`cache_by_config` 的设计解决了一个微妙的问题：共享同一目录的两个会话可能有不同的配置层（例如不同的 role 或 session flags），导致 Skill 集合不同。如果只按 cwd 缓存，一个会话的配置可能泄漏到另一个会话。按配置状态做 key 避免了这个问题。

### 依赖的声明式管理

Skill 可以声明 MCP 依赖和环境变量依赖，系统会：
- 自动检测缺失的 MCP 服务器并提示安装
- 自动完成 OAuth 认证流程
- 缺失的环境变量通过交互式弹窗向用户请求

这让 Skill 成为一个自包含的扩展单元，用户不需要手动配置运行环境。

### 隐式触发的实用价值

隐式触发机制让 Skill 能够在用户没有显式提及的情况下自动关联。当 Agent 执行 `python .agents/skills/my-skill/scripts/foo.py` 时，系统能自动识别这涉及 `my-skill`，从而提供上下文和遥测。这种设计让 Skill 的使用更自然，不需要用户记住触发语法。

### 协作模式与 Skill 的正交设计

协作模式控制 Agent 的行为风格（如何工作），Skill 提供领域知识（做什么）。两者正交组合，不互相耦合，各自独立扩展。这比将行为和知识混在一起的设计更灵活。
