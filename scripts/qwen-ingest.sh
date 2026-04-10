#!/bin/bash
# Qwen CLI 源文档预处理：生成摘要 + 提取实体/概念
# 用法: ./scripts/qwen-ingest.sh raw/xxx.md
# 输出: 结构化 markdown，供 Claude Code 做深度整合

set -e
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
FILE="$1"
if [ -z "$FILE" ] || [ ! -f "$FILE" ]; then
    echo "用法: $0 <raw/文件路径>"
    exit 1
fi

CONTENT=$(cat "$FILE")
FILENAME=$(basename "$FILE")
CONTEXT=$(cat "$SCRIPT_DIR/qwen-context.md")

qwen -y "你是知识库预处理助手。根据以下 wiki schema 约定，分析文档并输出结构化结果（纯 markdown，不要修改任何文件）。

${CONTEXT}

---

## 源文档摘要
（3-5 句话概括核心内容。用于创建 type: source 页面）

## 提取的实体（type: entity）
（人名、项目名、工具名、公司名。每行格式：- 实体名 | 建议tags | 一句话说明）

## 提取的概念（type: concept）
（技术概念、理论、方法论。每行格式：- 概念名 | 建议tags | 一句话说明）

## 建议关联
（用 [[页面名]] 格式，列出与现有 wiki 页面可能关联的方向）

## 信息可信度评估
（对文档中关键声明的 confidence 初评：high/medium/low，说明理由）

---
文档来源: raw/${FILENAME}

${CONTENT}" 2>/dev/null
