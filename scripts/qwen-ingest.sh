#!/bin/bash
# Qwen CLI 源文档预处理：生成摘要 + 提取实体/概念
# 用法: ./scripts/qwen-ingest.sh raw/xxx.md
# 输出: 结构化 markdown，供 Claude Code 做深度整合

set -e
FILE="$1"
if [ -z "$FILE" ] || [ ! -f "$FILE" ]; then
    echo "用法: $0 <raw/文件路径>"
    exit 1
fi

CONTENT=$(cat "$FILE")
FILENAME=$(basename "$FILE")

qwen -y "你是知识库助手。请阅读以下文档，输出结构化分析（纯 markdown，不要修改任何文件）：

## 摘要
（3-5 句话概括核心内容）

## 关键实体
（提取文中提到的人名、项目名、工具名、公司名等，每行一个，格式：- 实体名：一句话说明）

## 关键概念
（提取核心技术概念、理论、方法论，每行一个，格式：- 概念名：一句话说明）

## 与现有知识可能关联的点
（如果有 wiki 中可能已存在的实体或概念，列出建议关联方向）

---
文档来源: ${FILENAME}

${CONTENT}" 2>/dev/null
