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

**Ingest**：读 `raw/` 中的源 → 提取关键信息，与用户讨论要点 → 创建 source 摘要页 → 更新相关 entity/concept 页（单个源可能影响 10-15 个 wiki 页面）→ 更新 `wiki/index.md` → 追加 `wiki/log.md`

**Query**：先读 `wiki/index.md` 定位相关页面（中等规模 ~100 源、~数百页面时 index 足够）→ 读相关页 → 综合回答并标注 `[[]]` 来源 → 有价值的回答创建 query 页存入 wiki（好的回答不应消失在聊天记录中）

**Lint**：检测矛盾声明、孤立页面（无 inbound 链接）、重要概念缺少独立页面、缺失交叉引用、过时信息、可通过网络搜索填补的数据缺口

## 索引与日志

`wiki/index.md`：内容目录，按页面类型分组，每页一行（链接 + 一句话摘要）。每次 ingest/query 后更新。查询时先读 index 定位再深入。

`wiki/log.md`：追加式操作记录，不修改旧条目。格式 `## [YYYY-MM-DD] ingest | 源标题`（可用 `grep "^## \[" log.md | tail -5` 快速查看最近操作）

## 自动化脚本

- `python3 scripts/update-index.py` — 扫描 wiki frontmatter 重新生成 index.md（机械操作，无需 LLM）
- `python3 scripts/lint-wiki.py` — 校验 frontmatter、检测孤立页面和断链
- git pre-commit hook 已配置：wiki/ 有变更时自动运行 lint-wiki.py

## 约定

- 全中文内容，技术术语保留英文原文；文件名用中文
- 内部链接用 `[[]]` 双链格式
- `raw/` 中文件不可修改
- 每次 ingest/query 后运行 `update-index.py` 并手动更新 log.md
