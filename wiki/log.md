# 操作日志

> 追加式记录，不要修改已有条目。

## [2026-04-09] init | 知识库初始化

- 创建 CLAUDE.md schema
- 创建 wiki/index.md 和 wiki/log.md
- 初始化 git 仓库并关联远端

## [2026-04-10] ingest | Claude Code 源代码深度分析

- 摄入 8 份 Claude Code 源代码分析报告（~5 万字）
- 创建主 source 页面：[[Claude Code 源代码深度分析]]
- 创建 entity 页面：[[Claude Code]]
- 创建 concept 页面：[[异步生成器模式]]、[[状态不可变更新]]、[[上下文压缩]]、[[权限控制]]、[[流式工具执行]]、[[多层错误恢复]]、[[Withholding 机制]]、[[MCP 协议]]
- 更新 CLAUDE.md：完善 ingest 流程描述（三阶段流程 + checklist）

## [2026-04-10] ingest + schema update | Claude Code 补充概念 + 完善 Query/Lint 流程

- 补充创建 5 个 concept 页面：[[Agent 系统]]、[[Agent 分叉机制]]、[[任务系统]]、[[工具系统]]、[[记忆系统]]
- 完善 CLAUDE.md：
  - Query 操作：三阶段流程（定位 → 综合 → 存档）+ query 页面规范 + checklist
  - Lint 操作：三阶段流程（机械 → 语义 → 修复）+ 触发时机 + checklist
- 运行 lint-wiki.py：✅ 通过

## [2026-04-10] schema update | 添加 Edit/Maintenance 操作 + Tag 规范

- CLAUDE.md 新增：
  - Edit 操作：三阶段流程（理解意图 → 执行修改 → 验证记录）+ 影响分析表 + checklist
  - Maintenance 操作：三阶段流程（分析 → 执行 → 验证）+ 决策树 + checklist
  - Tag 规范：命名规则、分类建议、tag 索引机制（wiki/tags.md）
  - 操作后更新对照表
