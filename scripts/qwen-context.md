# Wiki Schema 上下文（供 Qwen CLI 使用）

## 页面类型
- entity: 实体（人、项目、工具、公司）
- concept: 概念（理论、方法论、技术概念）
- source: 源文档摘要（对应 raw/ 中的文件）
- comparison: 对比分析
- synthesis: 多源综合
- query: 有价值的查询结果存档

## Frontmatter 格式
title, type, tags, created, updated, sources, related, confidence(high/medium/low)

## 约定
- 内容用中文，技术术语保留英文
- 内部链接用 [[页面名]] 双链格式
- wiki 页面存放在 wiki/ 目录，原始文档存放在 raw/
