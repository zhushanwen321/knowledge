#!/bin/bash
# Qwen CLI 语义 lint：检测 wiki 中的潜在矛盾和过时信息
# 用法: ./scripts/qwen-lint.sh [wiki目录]
# 输出: 潜在问题列表，供 Claude Code 复核

set -e
WIKI_DIR="${1:-wiki}"

# 收集所有 wiki 页面内容（排除 index.md 和 log.md）
PAGES=""
for f in "$WIKI_DIR"/*.md; do
    [ -f "$f" ] || continue
    NAME=$(basename "$f")
    [ "$NAME" = "index.md" ] || [ "$NAME" = "log.md" ] && continue
    PAGES="${PAGES}

--- ${NAME} ---
$(cat "$f")"
done

if [ -z "$PAGES" ]; then
    echo "wiki 目录中没有页面可供检查"
    exit 0
fi

qwen -y "你是知识库维护助手。请检查以下 wiki 页面，找出潜在问题（纯 markdown 输出，不要修改任何文件）：

检查项：
1. 矛盾声明：不同页面中对同一事物的描述是否矛盾
2. 过时信息：某页面的声明是否可能已被其他页面更新
3. 缺失交叉引用：多个页面讨论同一概念但未互相链接
4. 重复内容：是否有高度重叠的页面可以合并

对每个问题，输出：
- 问题描述
- 涉及的页面（文件名）
- 建议的处理方式

${PAGES}" 2>/dev/null
