# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 项目概述

基于 Karpathy LLM Wiki 模式的个人知识库。LLM 负责维护 wiki，用户负责策展和提问。

## 架构

三层结构：`raw/`（原始文档，不可变）→ `wiki/`（LLM 生成的结构化知识）→ `outputs/`（查询输出物）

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

**页面类型**：entity（实体：人/项目/工具）、concept（概念/理论/方法论）、source（源文档摘要）、comparison（对比分析）、synthesis（多源综合）、query（有价值的查询结果存档）

## 操作

**Ingest**：读源 → 提取信息 → 创建 source 页 → 更新相关 entity/concept 页 → 更新 index.md → 追加 log.md

**Query**：先查 index.md 定位 → 读相关页 → 综合回答（标注 `[[]]` 来源）→ 有价值的回答存为 query 页

**Lint**：检测矛盾声明、孤立页面、缺失交叉引用、过时信息

## 约定

- 全中文内容，技术术语保留英文；文件名用中文
- 内部链接用 `[[]]` 双链格式
- `raw/` 中文件不可修改
- 每次 ingest/query 必须同步更新 `wiki/index.md` 和 `wiki/log.md`
- log.md 条目格式：`## [YYYY-MM-DD] ingest | 源标题`，追加式，不修改旧条目
