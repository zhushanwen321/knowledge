# 个人知识库 Schema

本文件是知识库的核心配置（Karpathy LLM Wiki 模式中的 "The schema"），指导 LLM 如何维护 wiki。
设计原文见 `raw/llm.md`。本文件应随使用持续演化 — 发现更好的约定时及时更新。

## 核心原则

LLM 写 wiki，用户读 wiki。用户负责策展（添加源）和提问，LLM 负责摘要、交叉引用、一致性维护等所有书面工作。
知识编译一次后持续更新，而非每次查询重新检索。wiki 是持久、复利的产物。

## 架构

`raw/`（原始文档，不可变，LLM 只读）→ `wiki/`（LLM 生成的结构化知识，LLM 写用户读）→ `outputs/`（查询输出物）

## Wiki 页面规范

每个 wiki 页面必须包含 YAML frontmatter：

```yaml
---
title: 标题
type: entity | concept | source | comparison | synthesis | query
tags: [标签]
created: YYYY-MM-DD
updated: YYYY-MM-DD
sources: [raw/xxx.md]       # 关联原始文档
related: [[页面名]]          # 双链交叉引用
confidence: high | medium | low
---
```

**页面类型**：entity（实体：人/项目/工具）、concept（概念/理论/方法论）、source（源文档摘要，对应 raw/ 中的文件）、comparison（对比分析）、synthesis（多源综合）、query（有价值的查询结果存档）

## 操作

### Ingest（摄入）

```
用户放入 raw/ 文件 → Qwen CLI 预处理（快速摘要 + 提取实体/概念）→
Claude 深度整合（交叉引用、更新关联页面）→ 自动更新 index.md → 追加 log.md
```

- 预处理：`./scripts/qwen-ingest.sh raw/xxx.md`（Qwen CLI，快速低成本）
- 深度整合由 Claude 完成：创建 source 页、更新 entity/concept 页、处理矛盾
- 单个源可能影响 10-15 个 wiki 页面

### Query（查询）

先读 `wiki/index.md` 定位（中等规模 ~100 源、~数百页面时足够）→ 读相关页 → 综合回答并标注 `[[]]` 来源 → 有价值的回答创建 query 页存入 wiki

### Lint（健康检查）

```
lint-wiki.py（机械：frontmatter、孤立页面、断链）→
Qwen CLI 语义初筛（矛盾、过时、缺失引用）→
Claude 复核并修复
```

- 机械层：git pre-commit 自动触发
- 语义初筛：`./scripts/qwen-lint.sh`（Qwen CLI）
- 深度修复由 Claude 完成

## 索引与日志

`wiki/index.md`：内容目录，按页面类型分组，每页一行（链接 + 一句话摘要）。每次 ingest/query 后更新。查询时先读 index 定位再深入。

`wiki/log.md`：追加式操作记录，不修改旧条目。格式 `## [YYYY-MM-DD] ingest | 源标题`（可用 `grep "^## \[" log.md | tail -5` 快速查看最近操作）

## 自动化

| 工具 | 功能 | 触发方式 |
|------|------|---------|
| `scripts/lint-wiki.py` | 校验 frontmatter、孤立页面、断链 | git pre-commit 自动 |
| `scripts/update-index.py` | 从 frontmatter 生成 index.md | git pre-commit 自动 |
| `scripts/qwen-ingest.sh` | Qwen 快速摘要 + 提取实体/概念 | ingest 时手动调用 |
| `scripts/qwen-lint.sh` | Qwen 语义初筛（矛盾、过时） | lint 时手动调用 |

分工原则：Qwen 做初筛和格式化（快、便宜），Claude 做深度整合和判断（准、贵）。

## 约定

- 全中文内容，技术术语保留英文原文；文件名用中文
- 内部链接用 `[[]]` 双链格式
- `raw/` 中文件不可修改
- 每次 ingest/query 后手动更新 log.md（index.md 由 git hook 自动更新）
