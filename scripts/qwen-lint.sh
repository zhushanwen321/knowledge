#!/bin/bash
# Qwen CLI 语义 lint：检测 wiki 中的潜在矛盾和过时信息
# 用法: ./scripts/qwen-lint.sh [wiki目录]
# 输出: 潜在问题列表，供 Claude Code 复核

set -e
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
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

CONTEXT=$(cat "$SCRIPT_DIR/qwen-context.md")

qwen -y "你是知识库维护助手。根据以下 wiki schema 约定，检查 wiki 页面健康状况（纯 markdown 输出，不要修改任何文件）。

${CONTEXT}

---

检查项：
1. 矛盾声明：不同页面对同一事物的描述矛盾，注意比对 confidence 字段
2. 过时信息：某页面的声明已被其他页面（updated 更新）覆盖
3. 缺失交叉引用：多页讨论同一实体/概念但未用 [[页面名]] 互链
4. 重复内容：高度重叠的页面建议合并
5. frontmatter 问题：缺少必填字段、type 不合规、tags 不准确

对每个问题输出：
- **[严重程度: 高/中/低]** 问题描述
- 涉及页面：文件名
- 建议处理方式

${PAGES}" 2>/dev/null
