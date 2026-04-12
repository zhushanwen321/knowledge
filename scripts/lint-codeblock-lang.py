#!/usr/bin/env python3
"""检查 markdown 文件中的代码块是否都指定了语言。

找出 ```（无语言标识）的代码块，要求所有代码块必须显式声明语言，
如 ```python、```java、```mermaid 等。

用法: python3 scripts/lint-codeblock-lang.py file1.md file2.md ...
退出码: 0 = 通过, 1 = 存在无语言代码块
"""

import sys


def check_file(filepath):
    """返回 [(行号, 前后文摘要), ...] 列表"""
    issues = []
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except OSError as e:
        print(f"[error] 无法读取: {filepath}: {e}", file=sys.stderr)
        return issues

    in_frontmatter = False
    in_codeblock = False
    i = 0
    while i < len(lines):
        line = lines[i]

        # 跳过 frontmatter
        if i == 0 and line.strip() == "---":
            in_frontmatter = True
            i += 1
            continue
        if in_frontmatter:
            if line.strip() == "---":
                in_frontmatter = False
            i += 1
            continue

        stripped = line.rstrip("\n")
        if stripped.startswith("```"):
            if in_codeblock:
                # 闭合 ```，跳过
                in_codeblock = False
            else:
                # 开启代码块，检查是否有语言标识
                rest = stripped[3:]
                if rest == "" or rest.isspace():
                    preview = lines[i + 1].rstrip("\n") if i + 1 < len(lines) else ""
                    issues.append((i + 1, preview))
                else:
                    in_codeblock = True

        i += 1

    return issues


def main():
    files = sys.argv[1:]
    if not files:
        sys.exit(0)

    total = 0
    for filepath in files:
        issues = check_file(filepath)
        if issues:
            total += len(issues)
            for line_no, preview in issues:
                # 截断预览行，避免过长
                short = preview[:60] + "..." if len(preview) > 60 else preview
                print(f"[无语言代码块] {filepath}:{line_no}  预览: {short}")

    if total > 0:
        print(f"\n共 {total} 个代码块未指定语言", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
