#!/usr/bin/env bash
# PostToolUse hook: 在 Write/Edit .md 文件后检查代码块语言标识
# 从 stdin 读取 tool_input JSON，输出 JSON 到 stdout
FILE=$(jq -r '.tool_input.file_path // empty' 2>/dev/null) || exit 0
[ -z "$FILE" ] && exit 0
[[ "$FILE" != *.md ]] && exit 0
# 跳过 raw/ 目录（原始文档不可变）和 .git/
[[ "$FILE" == */raw/* ]] && exit 0
[[ "$FILE" == */.git/* ]] && exit 0

# 代码块语言检查
ISSUES=$(python3 scripts/lint-codeblock-lang.py "$FILE" 2>/dev/null) || true
COUNT=$(echo "$ISSUES" | grep -c '^\[无语言代码块\]' || echo 0)
[ "$COUNT" -eq 0 ] && exit 0

SAMPLE=$(echo "$ISSUES" | head -3 | sed 's/\\/\\\\/g; s/"/\\"/g' | tr '\n' ' ')
printf '{"hookSpecificOutput":{"hookEventName":"PostToolUse","additionalContext":"发现 %d 个无语言代码块在 %s，请为代码块添加语言标识（如 text、python、mermaid 等）。示例: %s"}}' \
  "$COUNT" "$(basename "$FILE")" "$SAMPLE"
